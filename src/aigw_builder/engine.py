"""The container engine CLI (docker, podman or buildah) that pulls, inspects, runs and builds images.

Registry auth is left to the user's existing `<engine> login`. The engine is chosen once per command (see
`select`); the module-level functions act on the selected engine.
"""

from __future__ import annotations

import json
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

ENGINES = ("docker", "podman", "buildah")
DEFAULT_ENGINE = "docker"
ENGINE_ENV = "AIGW_BUILDER_ENGINE"

AUTH_ERROR_MARKERS = ("unauthorized", "denied", "authentication required", "no basic auth credentials")
# Go settings passed on to the gateway builder when set, e.g. for a Go proxy or policies in private repositories.
BUILDER_ENV_PASSTHROUGH = ("GOPROXY", "GOPRIVATE", "GONOPROXY", "GONOSUMDB", "GOSUMDB", "GOINSECURE", "GOFLAGS")
# Entrypoint of the gateway-builder image, used when it cannot be read from the image (buildah does not run it).
DEFAULT_BUILDER_ENTRYPOINT = ["/usr/local/bin/gateway-builder",
                              "-system-build-lock", "/api-platform/gateway/system-policies/system-build-lock.yaml"]
WORKSPACE_MOUNT = "/workspace"

Copier = Callable[[str, Path], bool]


class EngineError(Exception):
    pass


class EngineAuthError(EngineError):
    pass


def run(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    """Run a command and capture its output."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise EngineError(f"{cmd[0]} not found on PATH") from exc
    if check and proc.returncode != 0:
        raise EngineError(f"`{' '.join(cmd)}` failed: {(proc.stderr or proc.stdout).strip()}")
    return proc


def stream(cmd: List[str], env: Optional[Dict[str, str]] = None) -> int:
    """Run a command with its output going straight to the terminal; returns its exit code."""
    try:
        return subprocess.run(cmd, env=dict(os.environ, **env) if env else None).returncode
    except FileNotFoundError as exc:
        raise EngineError(f"{cmd[0]} not found on PATH") from exc


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[=>78]")


def show_progress() -> bool:
    """Whether pulls can draw progress bars: stderr is a terminal and a pseudo-terminal can be opened (POSIX)."""
    return os.name == "posix" and sys.stderr.isatty()


def run_on_terminal(cmd: List[str]) -> Tuple[int, str]:
    """Run a command on a pseudo-terminal, so it shows its interactive progress, copying what it writes to our
    stderr as it comes. Returns the exit code and the end of its output as plain text (escape codes removed,
    progress redraws turned into lines), to explain a failure."""
    import fcntl
    import pty
    import termios

    master, slave = pty.openpty()
    try:  # draw the bars at the width of the real terminal
        fcntl.ioctl(slave, termios.TIOCSWINSZ, fcntl.ioctl(sys.stderr.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        pass
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave, close_fds=True)
    except FileNotFoundError as exc:
        os.close(master)
        raise EngineError(f"{cmd[0]} not found on PATH") from exc
    finally:
        os.close(slave)
    tail = bytearray()
    sys.stderr.flush()
    try:
        while True:
            try:
                data = os.read(master, 65536)
            except OSError:  # EIO on Linux once the command has closed the terminal
                break
            if not data:
                break
            os.write(sys.stderr.fileno(), data)
            tail += data
            del tail[:-16384]
    finally:
        os.close(master)
        code = proc.wait()
    text = _ANSI_RE.sub("", tail.decode("utf-8", errors="replace"))
    return code, "\n".join(part.strip() for part in re.split(r"[\r\n]+", text))


def registry_host(image: str) -> str:
    first = image.split("/", 1)[0]
    if "/" in image and ("." in first or ":" in first or first == "localhost"):
        return first
    return "docker.io"


_ARCH_ALIASES = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64", "amd64": "amd64"}


def normalize_arch(raw: str) -> str:
    return _ARCH_ALIASES.get(raw.lower(), raw.lower())


def _selinux_enforcing() -> bool:
    return sys.platform.startswith("linux") and Path("/sys/fs/selinux/enforce").is_file()


def builder_env(target_arch: Optional[str] = None) -> Dict[str, str]:
    """Environment of the gateway-builder run: TARGETARCH for a cross build, plus the Go settings that are set."""
    env = {k: os.environ[k] for k in BUILDER_ENV_PASSTHROUGH if os.environ.get(k)}
    if target_arch:
        env["TARGETARCH"] = target_arch
    return env


def builder_args(controller: str, runtime: str) -> List[str]:
    return ["-gateway-controller-base-image", controller, "-gateway-runtime-base-image", runtime]


class DockerEngine:
    """docker, or a CLI that takes the same commands (podman, see PodmanEngine)."""

    kind = "docker"
    info_check = ["info", "--format", "{{.ServerVersion}}"]
    arch_format = "{{.Architecture}}"
    unreachable = "the Docker daemon is not reachable (is Docker / Rancher Desktop running?)"

    def __init__(self, binary: Optional[str] = None) -> None:
        self.binary = binary or self.kind

    @property
    def name(self) -> str:
        return self.kind

    def cmd(self, *args: str) -> List[str]:
        return [self.binary, *args]

    # ------------------------------------------------------------------ images

    def check(self) -> None:
        if not shutil.which(self.binary):
            raise EngineError(f"{self.binary} not found on PATH")
        proc = run(self.cmd(*self.info_check), check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            raise EngineError(self.unreachable + (f"\n  {self.name}: {detail[-1]}" if detail else ""))

    def host_arch(self) -> str:
        """Architecture the engine runs containers on (the VM on macOS), as a Go/OCI name (amd64, arm64...)."""
        proc = run(self.cmd("info", "--format", self.arch_format), check=False)
        raw = proc.stdout.strip() if proc.returncode == 0 else ""
        return normalize_arch(raw or _platform.machine())

    def image_exists(self, image: str) -> bool:
        return run(self.cmd("image", "inspect", image), check=False).returncode == 0

    def image_available(self, image: str) -> bool:
        """True if the image is in the local store or its manifest can be read from the registry (nothing is pulled)."""
        return self.image_exists(image) or run(self.cmd("manifest", "inspect", image), check=False).returncode == 0

    def pull(self, image: str, platform: Optional[str] = None) -> None:
        """Pull an image. On a terminal the engine draws its own progress bars (on stderr, so --json output on
        stdout stays clean); otherwise it pulls quietly after one 'Pulling' line."""
        opts = ["--platform", platform] if platform else []
        sys.stdout.flush()
        if show_progress():
            print(f"Pulling {image}", file=sys.stderr, flush=True)
            code, output = run_on_terminal(self.cmd("pull", *opts, image))
            if code == 0:
                return
            lines = [ln for ln in output.splitlines() if ln.strip()]
            msg = "\n".join(lines[-3:]) or f"exit code {code}"
        else:
            print(f"Pulling {image} ...", file=sys.stderr, flush=True)
            proc = run(self.cmd("pull", "--quiet", *opts, image), check=False)
            if proc.returncode == 0:
                return
            msg = (proc.stderr or proc.stdout).strip()
        lower = msg.lower()
        login = f"{self.name} login {registry_host(image)}"
        if "not found" in lower or "manifest unknown" in lower:
            # Harbor-style registries answer "unauthorized: project X not found" for a wrong path even when logged in.
            raise EngineError(
                f"Image not found: {image}. Check the registry prefix / image path in your config "
                f"(and that you are logged in with `{login}`).\n  {self.name}: {msg}"
            )
        if any(m in lower for m in AUTH_ERROR_MARKERS) or "403" in lower:
            raise EngineAuthError(
                f"Not authorized to pull {image}. Run `{login}` if you have not, and check that this tag exists "
                f"for your subscription (some registries answer 'unauthorized' for unknown tags).\n  {self.name}: {msg}"
            )
        raise EngineError(f"Failed to pull {image}: {msg}")

    def ensure_image(self, image: str, pull_if_missing: bool = True, platform: Optional[str] = None) -> bool:
        """Make sure an image is available locally. Returns True if it had to be pulled."""
        if self.image_exists(image):
            return False
        if not pull_if_missing:
            raise EngineError(f"Image {image} is not available locally (use --pull to fetch it)")
        self.pull(image, platform)
        return True

    def _inspect_format(self, image: str, fmt: str) -> Optional[object]:
        proc = run(self.cmd("image", "inspect", image, "--format", fmt), check=False)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout.strip() or "null")
        except json.JSONDecodeError:
            return None

    def image_labels(self, image: str) -> Dict[str, str]:
        return self._inspect_format(image, "{{json .Config.Labels}}") or {}

    @contextmanager
    def open_image(self, image: str) -> Iterator[Copier]:
        """A container made from the image (never started, so distroless images work), to copy files out of."""
        name = f"aigw-inspect-{uuid.uuid4().hex[:10]}"
        run(self.cmd("create", "--name", name, "--entrypoint", "/aigw-noop", image))
        try:
            yield lambda src, dest: run(self.cmd("cp", f"{name}:{src}", str(dest)), check=False).returncode == 0
        finally:
            run(self.cmd("rm", "-f", name), check=False)

    # ------------------------------------------------------------------ build

    def _volume(self, workspace: Path) -> str:
        # On SELinux hosts the container may only read a volume relabeled for it; the workspace is ours alone.
        return f"{workspace}:{WORKSPACE_MOUNT}" + (":Z" if _selinux_enforcing() else "")

    def builder_commands(self, image: str, workspace: Path, controller: str, runtime: str,
                         env: Dict[str, str]) -> Tuple[List[List[str]], List[List[str]]]:
        """Commands that run the gateway builder on `workspace`, and those that clean up after it (always run)."""
        cmd = self.cmd("run", "--rm", "-v", self._volume(workspace))
        for key, value in env.items():
            cmd += ["-e", f"{key}={value}"]
        return [cmd + [image] + builder_args(controller, runtime)], []

    def build_command(self, tag: str, context: Path, platform: Optional[str] = None,
                      no_cache: bool = False) -> List[str]:
        cmd = self.cmd("build", "-t", tag)
        if platform:
            cmd += ["--platform", platform]
        if no_cache:
            cmd.append("--no-cache")
        return cmd + [str(context)]

    def push_command(self, tag: str) -> List[str]:
        return self.cmd("push", tag)

    def build_env(self, buildx_builder: Optional[str], log: Callable[[str], None] = print) -> Dict[str, str]:
        """Extra environment for the image builds: BUILDX_BUILDER when the current builder does not load images."""
        builder = buildx_builder or self.loading_builder(log=log)
        return {"BUILDX_BUILDER": builder} if builder else {}

    # --- buildx ------------------------------------------------------------------------------------------
    # `docker build` is `docker buildx build`, which does not load the result into the local image store with a
    # docker-container builder (common with Docker Desktop / Rancher setups, and the only kind on a Podman socket):
    # the built images then stay in the build cache. A builder created with `default-load=true` loads them.

    LOADING_BUILDER = "aigw-builder"

    def buildx_builder_info(self, name: Optional[str] = None) -> Optional[Dict[str, str]]:
        """Driver and driver options of a buildx builder (current one if name is None); None if it doesn't exist."""
        proc = run(self.cmd("buildx", "inspect", *([name] if name else [])), check=False)
        if proc.returncode != 0:
            return None
        info = {"driver": "", "options": ""}
        for line in proc.stdout.splitlines():
            key, _, value = line.partition(":")
            key = key.strip().lower()
            if key == "driver" and not info["driver"]:
                info["driver"] = value.strip()
            elif key == "driver options":
                info["options"] += value.strip() + " "
            elif key == "name" and "name" not in info:
                info["name"] = value.strip()
        return info

    @staticmethod
    def _loads_images(info: Dict[str, str]) -> bool:
        return info.get("driver") == "docker" or 'default-load="true"' in info.get("options", "") \
            or "default-load=true" in info.get("options", "")

    def loading_builder(self, log: Callable[[str], None] = print) -> Optional[str]:
        """Name of a buildx builder that loads built images into the local store, or None if the current one does.

        Creates a dedicated `aigw-builder` builder (docker-container, default-load=true) when needed. The user's
        selected builder is left untouched; the name is passed to `docker build` through BUILDX_BUILDER.
        """
        current = self.buildx_builder_info()
        if current is None or self._loads_images(current):
            return None
        ours = self.buildx_builder_info(self.LOADING_BUILDER)
        if ours is not None and self._loads_images(ours):
            return self.LOADING_BUILDER
        if ours is not None:
            run(self.cmd("buildx", "rm", self.LOADING_BUILDER), check=False)
        log(f"current buildx builder ({current.get('name', '?')}, {current.get('driver')}) does not load images; "
            f"creating buildx builder '{self.LOADING_BUILDER}' with default-load=true")
        run(self.cmd("buildx", "create", "--name", self.LOADING_BUILDER, "--driver", "docker-container",
                     "--driver-opt", "default-load=true"))
        return self.LOADING_BUILDER


class PodmanEngine(DockerEngine):
    """podman: docker's commands, its own `info` fields, and builds that always land in the local store."""

    kind = "podman"
    info_check = ["info", "--format", "{{.Version.Version}}"]
    arch_format = "{{.Host.Arch}}"
    unreachable = "podman cannot reach its service (on macOS or Windows, is `podman machine` running?)"

    def build_env(self, buildx_builder: Optional[str], log: Callable[[str], None] = print) -> Dict[str, str]:
        if buildx_builder:
            log(f"output.buildx_builder ({buildx_builder}) only applies to docker; ignored with {self.name}")
        return {}


class BuildahEngine(PodmanEngine):
    """buildah: no daemon and no `docker run`; containers are made with `buildah from` and run with `buildah run`."""

    kind = "buildah"

    def check(self) -> None:
        if not shutil.which(self.binary):
            raise EngineError(f"{self.binary} not found on PATH")
        proc = run(self.cmd("version"), check=False)
        if proc.returncode != 0:
            raise EngineError(f"`{self.binary} version` failed: {(proc.stderr or proc.stdout).strip()}")

    def host_arch(self) -> str:
        proc = run(self.cmd("info"), check=False)
        raw = ""
        if proc.returncode == 0:
            try:
                raw = (json.loads(proc.stdout).get("host") or {}).get("arch", "")
            except (json.JSONDecodeError, AttributeError):
                raw = ""
        return normalize_arch(raw or _platform.machine())

    def image_exists(self, image: str) -> bool:
        return run(self.cmd("inspect", "--type", "image", image), check=False).returncode == 0

    def _inspect_format(self, image: str, fmt: str) -> Optional[object]:
        proc = run(self.cmd("inspect", "--type", "image", "--format", fmt, image), check=False)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout.strip() or "null")
        except json.JSONDecodeError:
            return None

    def image_labels(self, image: str) -> Dict[str, str]:
        return self._inspect_format(image, "{{json .OCIv1.Config.Labels}}") or {}

    def _entrypoint(self, image: str) -> List[str]:
        try:
            entrypoint = self._inspect_format(image, "{{json .OCIv1.Config.Entrypoint}}")
        except EngineError:
            entrypoint = None
        if isinstance(entrypoint, list) and entrypoint and all(isinstance(a, str) for a in entrypoint):
            return entrypoint
        return list(DEFAULT_BUILDER_ENTRYPOINT)

    # Rootless buildah can only mount a container's filesystem inside `buildah unshare`.
    _COPY_SCRIPT = 'mnt=$("$1" mount "$2") || exit 1; cp -R "$mnt$3" "$4"; rc=$?; "$1" umount "$2" >/dev/null; exit $rc'

    @contextmanager
    def open_image(self, image: str) -> Iterator[Copier]:
        name = f"aigw-inspect-{uuid.uuid4().hex[:10]}"
        run(self.cmd("from", "--name", name, image))

        def copy(src: str, dest: Path) -> bool:
            script = ["sh", "-c", self._COPY_SCRIPT, "sh", self.binary, name, src, str(dest)]
            cmd = script if os.geteuid() == 0 else self.cmd("unshare", *script)
            return run(cmd, check=False).returncode == 0

        try:
            yield copy
        finally:
            run(self.cmd("rm", name), check=False)

    def builder_commands(self, image: str, workspace: Path, controller: str, runtime: str,
                         env: Dict[str, str]) -> Tuple[List[List[str]], List[List[str]]]:
        # `buildah run` ignores the image's entrypoint (which adds the system policies), so it is passed explicitly.
        name = f"aigw-gateway-builder-{uuid.uuid4().hex[:10]}"
        run_cmd = self.cmd("run", "--volume", self._volume(workspace), "--workingdir", WORKSPACE_MOUNT)
        for key, value in env.items():
            run_cmd += ["--env", f"{key}={value}"]
        run_cmd += [name, "--", *self._entrypoint(image), *builder_args(controller, runtime)]
        return [self.cmd("from", "--name", name, image), run_cmd], [self.cmd("rm", name)]


_KINDS = {"docker": DockerEngine, "podman": PodmanEngine, "buildah": BuildahEngine}
_current: DockerEngine = DockerEngine()


def engine_for(spec: Optional[str]) -> DockerEngine:
    """The engine for a name (docker, podman, buildah) or a path to one of those binaries."""
    spec = (spec or DEFAULT_ENGINE).strip()
    base = Path(spec).name.lower()
    m = re.match(r"^(docker|podman|buildah)(?:[-.].*)?$", base)
    if not m:
        raise EngineError(f"unknown container engine {spec!r}: expected {', '.join(ENGINES)}, or a path to one of them")
    return _KINDS[m[1]](spec)


def select(spec: Optional[str]) -> DockerEngine:
    """Make the engine for `spec` the one used by this module's functions, and return it."""
    global _current
    _current = engine_for(spec)
    return _current


def current() -> DockerEngine:
    return _current


def check() -> None:
    _current.check()


def host_arch() -> str:
    return _current.host_arch()


def image_exists(image: str) -> bool:
    return _current.image_exists(image)


def image_available(image: str) -> bool:
    return _current.image_available(image)


def ensure_image(image: str, pull_if_missing: bool = True, platform: Optional[str] = None) -> bool:
    return _current.ensure_image(image, pull_if_missing, platform)


def image_labels(image: str) -> Dict[str, str]:
    return _current.image_labels(image)


def open_image(image: str):
    return _current.open_image(image)
