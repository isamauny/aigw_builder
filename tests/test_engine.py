from pathlib import Path

import pytest
import yaml

from aigw_builder import builder, engine as eng
from aigw_builder.builder import BuildPlan, build_steps, prepare_workspace
from aigw_builder.config import PolicyRef, parse_config
from aigw_builder.engine import BuildahEngine, DockerEngine, EngineError, PodmanEngine, engine_for

WS = Path("/ws")


@pytest.fixture(autouse=True)
def restore_engine():
    yield
    eng.select(None)


@pytest.fixture(autouse=True)
def no_go_env(monkeypatch):
    for key in eng.BUILDER_ENV_PASSTHROUGH:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(eng, "_selinux_enforcing", lambda: False)


def _cfg(tmp_path: Path, **output):
    return parse_config({"gateway": {"version": "1.2.1", "name": "gw"}, "output": output}, tmp_path / "aigw.yaml")


def test_engine_names_and_paths() -> None:
    assert type(engine_for(None)) is DockerEngine and engine_for(None).binary == "docker"
    assert type(engine_for("podman")) is PodmanEngine
    assert type(engine_for("/opt/bin/buildah")) is BuildahEngine
    assert engine_for("/opt/bin/buildah").binary == "/opt/bin/buildah"
    assert type(engine_for("podman-remote")) is PodmanEngine
    with pytest.raises(EngineError, match="unknown container engine"):
        engine_for("nerdctl")


def test_docker_steps(tmp_path: Path) -> None:
    eng.select("docker")
    cfg = _cfg(tmp_path, repository="r.example.com/x", push=True, no_cache=True)
    steps = build_steps(cfg, WS)
    prefix = "ghcr.io/wso2/api-platform"
    assert steps.builder == [[
        "docker", "run", "--rm", "-v", "/ws:/workspace", f"{prefix}/gateway-builder:1.2.1",
        "-gateway-controller-base-image", f"{prefix}/gateway-controller:1.2.1",
        "-gateway-runtime-base-image", f"{prefix}/gateway-runtime:1.2.1",
    ]]
    assert steps.cleanup == []
    assert steps.images == [
        ["docker", "build", "-t", "r.example.com/x/gw-gateway-runtime:1.2.1", "--no-cache", "/ws/output/gateway-runtime"],
        ["docker", "build", "-t", "r.example.com/x/gw-gateway-controller:1.2.1", "--no-cache",
         "/ws/output/gateway-controller"],
    ]
    assert steps.push == [["docker", "push", "r.example.com/x/gw-gateway-runtime:1.2.1"],
                          ["docker", "push", "r.example.com/x/gw-gateway-controller:1.2.1"]]


def test_podman_steps_local_cross_platform(tmp_path: Path, monkeypatch) -> None:
    eng.select("podman")
    monkeypatch.setenv("GOPROXY", "https://proxy.example.com")
    monkeypatch.setattr(eng, "_selinux_enforcing", lambda: True)
    steps = build_steps(_cfg(tmp_path, platform="linux/amd64"), WS)
    run = steps.builder[0]
    assert run[:5] == ["podman", "run", "--rm", "-v", "/ws:/workspace:Z"]
    assert "TARGETARCH=amd64" in run and "GOPROXY=https://proxy.example.com" in run
    assert steps.images[0] == ["podman", "build", "-t", "localhost/gw-gateway-runtime:1.2.1", "--platform",
                               "linux/amd64", "/ws/output/gateway-runtime"]
    assert steps.push == []  # local images are never pushed


def test_buildah_steps_pass_the_entrypoint(tmp_path: Path, monkeypatch) -> None:
    eng.select("buildah")
    monkeypatch.setattr(BuildahEngine, "_inspect_format", lambda self, image, fmt: ["/bin/gb", "-lock", "/l.yaml"])
    steps = build_steps(_cfg(tmp_path, platform="linux/arm64"), WS)
    create, run = steps.builder
    name = create[3]
    assert create == ["buildah", "from", "--name", name, "ghcr.io/wso2/api-platform/gateway-builder:1.2.1"]
    assert run[:6] == ["buildah", "run", "--volume", "/ws:/workspace", "--workingdir", "/workspace"]
    assert run[run.index("--env") + 1] == "TARGETARCH=arm64"
    assert run[run.index(name):run.index(name) + 5] == [name, "--", "/bin/gb", "-lock", "/l.yaml"]
    assert steps.cleanup == [["buildah", "rm", name]]
    assert steps.images[1][:3] == ["buildah", "build", "-t"]


def test_buildah_falls_back_to_the_default_entrypoint(tmp_path: Path, monkeypatch) -> None:
    eng.select("buildah")

    def missing(self, image, fmt):
        raise EngineError("buildah not found on PATH")

    monkeypatch.setattr(BuildahEngine, "_inspect_format", missing)
    run = build_steps(_cfg(tmp_path), WS).builder[1]
    assert run[run.index("--") + 1:run.index("--") + 4] == eng.DEFAULT_BUILDER_ENTRYPOINT


def test_buildx_builder_is_docker_only() -> None:
    logs = []
    assert PodmanEngine().build_env("mybuilder", log=logs.append) == {}
    assert "only applies to docker" in logs[0]
    assert DockerEngine().build_env("mybuilder") == {"BUILDX_BUILDER": "mybuilder"}


def test_workspace_copies_local_policies(tmp_path: Path, resolver) -> None:
    pol = tmp_path / "src" / "my-pol"
    pol.mkdir(parents=True)
    (pol / "policy-definition.yaml").write_text("name: my-pol\nversion: v1.0.0\n")
    cfg = parse_config({"gateway": {"version": "1.2.1", "name": "gw"},
                        "policies": [{"name": "my-pol", "path": "src/my-pol"}]}, tmp_path / "aigw.yaml")
    plan = BuildPlan(cfg=cfg, policies=[resolver.resolve_ref(cfg.policies[0]), resolver.resolve_ref(PolicyRef("cors"))])
    ws = tmp_path / "ws"
    prepare_workspace(plan, ws)
    doc = yaml.safe_load((ws / "build.yaml").read_text())
    assert doc["policies"][1] == {"name": "my-pol", "filePath": "policies/my-pol"}
    assert (ws / "policies" / "my-pol" / "policy-definition.yaml").is_file()
    assert (ws / "output").is_dir()
    # The review copy keeps the real location.
    assert yaml.safe_load(plan.build_yaml())["policies"][1]["filePath"] == str(pol.resolve())


def test_run_build_streams_each_step_and_collects_the_manifest(tmp_path: Path, monkeypatch, resolver) -> None:
    eng.select("podman")
    monkeypatch.setattr(builder, "WORKSPACE_ROOT", tmp_path / "workspaces")
    ran = []

    def fake_stream(cmd, env=None):
        ran.append(cmd)
        if cmd[1] == "run":  # the builder writes its output into the mounted workspace
            ws = Path(cmd[cmd.index("-v") + 1].split(":")[0])
            for c in builder.CONTEXTS:
                (ws / "output" / c).mkdir(parents=True)
            (ws / builder.MANIFEST_FILE).write_text("policies: []\n")
        return 0

    monkeypatch.setattr(eng, "stream", fake_stream)
    cfg = _cfg(tmp_path, repository="r.example.com/x", push=True)
    builder.run_build(BuildPlan(cfg=cfg, policies=[resolver.resolve_ref(PolicyRef("cors"))]), log=lambda m: None)
    assert [c[1] for c in ran] == ["run", "build", "build", "push", "push"]
    assert (cfg.build_files_dir / builder.MANIFEST_FILE).read_text() == "policies: []\n"
    assert list((tmp_path / "workspaces").iterdir()) == []  # workspace removed


def test_run_build_reports_the_failed_step(tmp_path: Path, monkeypatch, resolver) -> None:
    eng.select("docker")
    monkeypatch.setattr(builder, "WORKSPACE_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr(eng, "stream", lambda cmd, env=None: 3)
    cfg = _cfg(tmp_path)
    with pytest.raises(builder.StepFailed, match="gateway builder failed") as exc:
        builder.run_build(BuildPlan(cfg=cfg, policies=[resolver.resolve_ref(PolicyRef("cors"))]), log=lambda m: None)
    assert exc.value.code == 3
