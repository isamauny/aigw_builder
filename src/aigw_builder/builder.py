"""Plan and run a gateway image build.

A build has two steps, both run with the selected container engine (docker, podman or buildah):
  1. the gateway-builder image reads build.yaml from a workspace directory, compiles the policy engine with every
     policy, and writes two build contexts to <workspace>/output (gateway-runtime/ and gateway-controller/);
  2. the two images are built from those contexts (and pushed, if asked).
"""

from __future__ import annotations

import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import engine as eng
from .buildfile import render, workspace_policy_path
from .config import BASE_IMAGE_RE, COMPONENTS, Config, PolicyRef
from .image_inspect import BASE_IMAGE_LABEL, ImageInventory, inspect_image
from .outdated import new_policies
from .resolver import DiffRow, ResolvedPolicy, ResolveError, Resolver, merge


class BuildError(Exception):
    pass


@dataclass
class BuildPlan:
    cfg: Config
    policies: List[ResolvedPolicy]
    diff: List[DiffRow] = field(default_factory=list)
    base_inventory: Optional[ImageInventory] = None
    errors: List[str] = field(default_factory=list)
    baseline_image: Optional[str] = None  # image the carried-over policies were read from
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def build_yaml(self) -> str:
        return render(self.cfg, self.policies)

    def output_images(self) -> List[str]:
        return self.cfg.output_images()


LAST_BUILD = "last"


def resolve_baseline(cfg: Config, from_image: Optional[str]) -> Tuple[str, bool]:
    """Image whose policies are carried over, and whether it may be pulled.

    None   -> the configured base controller image (default)
    "last" -> the controller image of the previous build of this config; must exist locally
    other  -> that image (e.g. an earlier build, local or in a registry)
    """
    if not from_image:
        return cfg.image("controller"), True
    if from_image == LAST_BUILD:
        image = cfg.last_build_image
        if not eng.image_exists(image):
            raise BuildError(
                f"no previous build of this config found locally ({image}). Build it first, or pass "
                "--from <controller image> to start from another image."
            )
        return image, False
    return from_image, True


BUILDER_VERSION_LABEL = "build.builder-version"
SNAPSHOT_RE = re.compile(r"-snapshot$", re.IGNORECASE)


def base_images_from_labels(controller: Dict[str, str], runtime: Dict[str, str],
                            image_available: Optional[Callable[[str], bool]] = None,
                            log: Callable[[str], None] = print) -> Dict[str, str]:
    """Base images of an earlier gateway build (by aigw-builder or `ap`), from the labels that the gateway builder's
    Dockerfiles put on the built controller and runtime images.

    The builder image is not recorded as such; it shares the controller's prefix and is tagged with the builder
    version. That version is what the builder reports about itself, which is not always a published tag (e.g.
    gateway-builder:1.2.0.15 reports 1.2.0.15-snapshot). With `image_available`, a builder tag that does not exist
    falls back to the label without its -snapshot suffix, then to the controller base tag (the builder and
    controller tags can differ, so the label's version is preferred). Without runtime labels (runtime image not
    available locally) the runtime base follows the controller.
    """
    base = controller.get(BASE_IMAGE_LABEL, "")
    if "/gateway-controller:" not in base:
        return {}
    prefix, tag = base.rsplit("/gateway-controller:", 1)
    version = controller.get(BUILDER_VERSION_LABEL) or tag
    builder = f"{prefix}/gateway-builder:{version}"
    if image_available and not image_available(builder):
        released = SNAPSHOT_RE.sub("", version)
        for candidate in dict.fromkeys(f"{prefix}/gateway-builder:{t}" for t in (released, tag) if t != version):
            if image_available(candidate):
                log(f"{builder} (from the {BUILDER_VERSION_LABEL} label) does not exist; using {candidate}")
                builder = candidate
                break
    return {
        "builder": builder,
        "controller": base,
        "runtime": runtime.get(BASE_IMAGE_LABEL) or f"{prefix}/gateway-runtime:{tag}",
    }


def base_images_of(image: str, pull: bool = True, log: Callable[[str], None] = print) -> Dict[str, str]:
    """Base images an earlier build of this controller image (and its sibling runtime image) was made from."""
    eng.check()
    eng.ensure_image(image, pull_if_missing=pull)
    runtime = image.replace("-gateway-controller:", "-gateway-runtime:")
    runtime_labels = eng.image_labels(runtime) if runtime != image and eng.image_exists(runtime) else {}
    images = base_images_from_labels(eng.image_labels(image), runtime_labels, eng.image_available, log)
    if not images:
        raise BuildError(f"{image} has no {BASE_IMAGE_LABEL} label, so it is not a gateway build (a stock image?); "
                         "pass -f <config> to say which base images to build on")
    return images


def recorded_base_images(image: str) -> Dict[str, str]:
    """Base images of a controller image already in the local store, for `outdated`: from its labels (nothing is
    pulled or probed; a -snapshot builder version is read as its release), or the image itself for a stock base
    image (<prefix>/gateway-controller:<tag>). Empty if neither tells."""
    runtime = image.replace("-gateway-controller:", "-gateway-runtime:")
    runtime_labels = eng.image_labels(runtime) if runtime != image and eng.image_exists(runtime) else {}
    images = base_images_from_labels(eng.image_labels(image), runtime_labels)
    if images:
        images["builder"] = SNAPSHOT_RE.sub("", images["builder"])
        return images
    m = BASE_IMAGE_RE.match(image)
    return {m["component"]: image} if m and m["component"] in COMPONENTS else {}


def base_prefix_from(image: str, labels: Dict[str, str]) -> Optional[str]:
    """Registry prefix of the base images a controller image was built on: from the build.base-image label, or
    from the reference itself for a stock image (<prefix>/gateway-controller:<tag>). None if neither tells."""
    m = BASE_IMAGE_RE.match(labels.get(BASE_IMAGE_LABEL, "")) or BASE_IMAGE_RE.match(image)
    return m["prefix"] if m else None


def base_prefix_of(image: str, pull: bool = True, platform: Optional[str] = None) -> Optional[str]:
    """base_prefix_from for an image, pulled first if needed."""
    eng.check()
    eng.ensure_image(image, pull_if_missing=pull, platform=platform)
    return base_prefix_from(image, eng.image_labels(image))


def resolve_base(resolver: Resolver, inventory: ImageInventory, cfg: Config) -> Tuple[Dict[str, ResolvedPolicy], List[str]]:
    """Resolve the base-image policies that will be carried over (overridden/excluded ones are skipped)."""
    skip = {p.name for p in cfg.policies} | set(cfg.exclude_base_policies)
    resolved: Dict[str, ResolvedPolicy] = {}
    errors: List[str] = []
    for installed in inventory.policies:
        if installed.name in skip:
            continue
        try:
            resolved[installed.name] = resolver.resolve_installed(installed)
        except ResolveError as exc:
            errors.append(str(exc))
    return resolved, errors


def add_new_policies(resolver: Resolver, cfg: Config, plan: BuildPlan) -> None:
    """Add every Policy Hub policy the plan does not build yet (and the config does not exclude), at its latest
    release. A policy that cannot be resolved is skipped with a warning rather than failing the build."""
    for summary in new_policies(resolver, [p.name for p in plan.policies] + cfg.exclude_base_policies):
        try:
            p = resolver.resolve_ref(PolicyRef(summary.name))
        except ResolveError as exc:
            plan.warnings.append(f"--include-new: skipped {exc}")
            continue
        p.origin = "hub"
        plan.policies.append(p)
        plan.diff.append(DiffRow(p.name, "added", "", p.version))
    plan.policies.sort(key=lambda p: p.name)
    plan.diff.sort(key=lambda r: r.name)


def plan_build(
    cfg: Config,
    resolver: Resolver,
    include_base: Optional[bool] = None,
    pull: bool = True,
    upgrade: Optional[str] = None,
    from_image: Optional[str] = None,
    include_new: bool = False,
) -> BuildPlan:
    """Resolve the final policy set.

    `upgrade` overrides cfg.upgrade_base_policies (none|patch|minor|latest). `from_image` takes the carried-over
    policies from another controller image (e.g. a previous build, or "last") instead of the base image; the
    build itself still uses the configured base images. `include_new` also adds the Policy Hub policies the
    build would not include otherwise (see add_new_policies).
    """
    plan = _plan_build(cfg, resolver, include_base, pull, upgrade, from_image)
    if include_new:
        add_new_policies(resolver, cfg, plan)
    return plan


def _plan_build(cfg: Config, resolver: Resolver, include_base: Optional[bool], pull: bool, upgrade: Optional[str],
                from_image: Optional[str]) -> BuildPlan:
    configured, errors = resolver.resolve_all(cfg.policies)
    keep_base = cfg.base_policies == "keep" if include_base is None else include_base
    if from_image:
        keep_base = True
    if not keep_base:
        return BuildPlan(cfg=cfg, policies=sorted(configured, key=lambda p: p.name), errors=errors)

    image, may_pull = resolve_baseline(cfg, from_image)
    inventory = inspect_image(image, pull=pull and may_pull, platform=cfg.output.platform)
    base, base_errors = resolve_base(resolver, inventory, cfg)
    level = upgrade or cfg.upgrade_base_policies
    if level != "none":
        base = {name: resolver.upgraded(p, level) for name, p in base.items()}
    final, diff = merge(inventory.policies, base, configured, cfg.exclude_base_policies)
    unknown_excludes = set(cfg.exclude_base_policies) - {p.name for p in inventory.policies}
    errors += base_errors
    if not from_image:
        # An earlier build may already lack an excluded policy, so only check against the stock base image.
        errors += [f"exclude_base_policies: {n} is not in the base image" for n in sorted(unknown_excludes)]
    return BuildPlan(cfg=cfg, policies=final, diff=diff, base_inventory=inventory, errors=errors,
                     baseline_image=image)


SUPPORTED_ARCHS = ("amd64", "arm64")  # the architectures the base images are published for


def target_arch(cfg: Config) -> Optional[str]:
    """CPU architecture of output.platform (linux/<arch>), or None to build for the engine host's own."""
    platform = cfg.output.platform
    return platform.split("/")[1] if platform else None


def check_platform(cfg: Config) -> None:
    """Reject output.platform settings a build cannot honour.

    One platform at a time: the gateway builder compiles the policy engine for one architecture per run (TARGETARCH,
    set from output.platform). Multi-platform images are not supported.
    """
    platform = cfg.output.platform
    if not platform:
        return
    targets = [t.strip() for t in platform.split(",") if t.strip()]
    if len(targets) > 1:
        raise BuildError(f"output.platform {platform!r}: multi-platform images are not supported; give a single "
                         f"platform such as linux/amd64, and build once per platform")
    parts = targets[0].split("/")
    if len(parts) != 2 or parts[0] != "linux" or parts[1] not in SUPPORTED_ARCHS:
        raise BuildError(f"output.platform {platform!r}: must be one of "
                         f"{', '.join('linux/' + a for a in SUPPORTED_ARCHS)}")
    cfg.output.platform = targets[0]


def preflight(cfg: Config, log=print) -> None:
    """Check the engine and pull the base images, so registry problems show before the long builder run."""
    eng.check()
    arch = target_arch(cfg)
    host = eng.host_arch() if arch else None
    if arch and arch != host:
        log(f"building linux/{arch} images on a linux/{host} host: the policy engine is cross-compiled, but the "
            "runtime image's RUN steps need emulation (QEMU / binfmt) in the container engine")
    for component in COMPONENTS:
        image = cfg.image(component)
        # The builder runs on the host's own architecture; only the two base images are for the target platform.
        if eng.ensure_image(image, pull_if_missing=True, platform=None if component == "builder" else cfg.output.platform):
            log(f"pulled {image}")


MANIFEST_FILE = "build-manifest.yaml"
CONTEXTS = ("gateway-runtime", "gateway-controller")  # build contexts written by the builder, in build order
# The builder's workspace is mounted into a container, so it lives under the home directory: Docker Desktop,
# Rancher Desktop and podman machine share it with their VM on macOS, unlike the system temp directory.
WORKSPACE_ROOT = Path.home() / ".cache" / "aigw-builder" / "workspaces"


class StepFailed(BuildError):
    def __init__(self, step: str, code: int) -> None:
        self.code = code
        super().__init__(f"{step} failed (exit {code})")


def write_build_file(plan: BuildPlan) -> Path:
    """Write build.yaml into the build-files directory and drop any manifest from an earlier build.

    The builder writes build-manifest.yaml (exact policies baked into the image), which is copied next to
    build.yaml, so both stay on disk for review. A stale manifest is removed first so the two never disagree.
    """
    directory = plan.cfg.build_files_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MANIFEST_FILE).unlink(missing_ok=True)
    path = directory / "build.yaml"
    path.write_text(plan.build_yaml())
    return path


def prepare_workspace(plan: BuildPlan, workspace: Path) -> None:
    """Lay out the builder's workspace: build.yaml, a copy of each local policy under policies/, empty output/."""
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "output").mkdir(exist_ok=True)
    for p in plan.policies:
        if p.kind == "local":
            shutil.copytree(p.ref, workspace / workspace_policy_path(p.name))
    (workspace / "build.yaml").write_text(render(plan.cfg, plan.policies, workspace=True))


@dataclass
class BuildSteps:
    """The commands of a build, in order. `cleanup` runs after the builder step, even when it fails."""
    engine: str
    builder: List[List[str]]
    cleanup: List[List[str]]
    images: List[List[str]]
    push: List[List[str]]

    def all(self) -> List[List[str]]:
        return self.builder + self.cleanup + self.images + self.push


def build_steps(cfg: Config, workspace: Path) -> BuildSteps:
    engine = eng.current()
    builder, cleanup = engine.builder_commands(cfg.image("builder"), workspace, cfg.image("controller"),
                                               cfg.image("runtime"), eng.builder_env(target_arch(cfg)))
    by_context = dict(zip(("gateway-controller", "gateway-runtime"), cfg.output_images()))
    images = [engine.build_command(by_context[c], workspace / "output" / c, cfg.output.platform, cfg.output.no_cache)
              for c in CONTEXTS]
    push = [engine.push_command(by_context[c]) for c in CONTEXTS] if cfg.output.push else []
    return BuildSteps(engine.binary, builder, cleanup, images, push)


def _run(cmds: List[List[str]], step: str, log, env: Optional[Dict[str, str]] = None) -> None:
    for cmd in cmds:
        log("$ " + shlex.join(cmd))
        code = eng.stream(cmd, env)
        if code != 0:
            raise StepFailed(step, code)


def run_build(plan: BuildPlan, log=print) -> None:
    """Run the build in a fresh workspace; raises StepFailed (with the exit code) if a step fails."""
    cfg = plan.cfg
    write_build_file(plan)
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="build-", dir=WORKSPACE_ROOT))
    try:
        prepare_workspace(plan, workspace)
        steps = build_steps(cfg, workspace)
        log("running the gateway builder (compiles the policy engine with every policy; this takes a while)")
        try:
            _run(steps.builder, "gateway builder", log)
        finally:
            for cmd in steps.cleanup:
                eng.run(cmd, check=False)
        manifest = workspace / MANIFEST_FILE
        if manifest.is_file():
            shutil.copyfile(manifest, cfg.build_files_dir / MANIFEST_FILE)
        missing = [c for c in CONTEXTS if not (workspace / "output" / c).is_dir()]
        if missing:
            raise BuildError(f"the gateway builder did not write {', '.join('output/' + c for c in missing)}")
        if cfg.output.output_dir:
            shutil.copytree(workspace / "output", cfg.output.output_dir, dirs_exist_ok=True)
            log(f"builder output copied to {cfg.output.output_dir}")
        _run(steps.images, "image build", log, eng.current().build_env(cfg.output.buildx_builder, log=log))
        _run(steps.push, "image push", log)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        if workspace.exists():
            log(f"could not remove the workspace {workspace} (files the builder container wrote as root?); "
                "delete it by hand")
