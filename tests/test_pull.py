import os
import subprocess
import sys

import pytest

from aigw_builder import engine as eng
from aigw_builder.engine import DockerEngine, EngineAuthError, EngineError, PodmanEngine

posix_only = pytest.mark.skipif(os.name != "posix", reason="pseudo-terminals are POSIX only")


@posix_only
def test_run_on_terminal_gives_the_command_a_terminal_and_returns_plain_text(capfd) -> None:
    script = ("import sys; print('tty' if sys.stdout.isatty() else 'pipe');"
              "sys.stdout.write('\\x1b[1mlayer 10%\\rlayer 100%\\x1b[0m\\n'); print('Error: denied'); sys.exit(3)")
    code, text = eng.run_on_terminal([sys.executable, "-c", script])
    assert code == 3
    assert text.split("\n")[:4] == ["tty", "layer 10%", "layer 100%", "Error: denied"]
    assert "layer 100%" in capfd.readouterr().err  # shown live, on stderr only
    with pytest.raises(EngineError, match="not found on PATH"):
        eng.run_on_terminal(["/nonexistent/docker", "pull", "x"])


def test_pull_with_progress_runs_without_quiet_and_classifies_errors(monkeypatch, capsys) -> None:
    calls = []

    def fake(cmd):
        calls.append(cmd)
        return 1, "Trying to pull...\nError: unauthorized: authentication required"

    monkeypatch.setattr(eng, "show_progress", lambda: True)
    monkeypatch.setattr(eng, "run_on_terminal", fake)
    with pytest.raises(EngineAuthError, match="podman login registry.wso2.com"):
        PodmanEngine().pull("registry.wso2.com/p/gateway-runtime:1.2.0.43", platform="linux/amd64")
    assert calls == [["podman", "pull", "--platform", "linux/amd64", "registry.wso2.com/p/gateway-runtime:1.2.0.43"]]
    assert "Pulling registry.wso2.com/p/gateway-runtime:1.2.0.43" in capsys.readouterr().err

    monkeypatch.setattr(eng, "run_on_terminal", lambda cmd: (0, ""))
    DockerEngine().pull("ghcr.io/x/y:1")


def test_pull_without_terminal_stays_quiet(monkeypatch, capsys) -> None:
    calls = []

    def fake_run(cmd, check=True):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "manifest unknown")

    monkeypatch.setattr(eng, "show_progress", lambda: False)
    monkeypatch.setattr(eng, "run", fake_run)
    with pytest.raises(EngineError, match="Image not found"):
        DockerEngine().pull("ghcr.io/x/y:9")
    assert calls == [["docker", "pull", "--quiet", "ghcr.io/x/y:9"]]
    assert "Pulling ghcr.io/x/y:9 ..." in capsys.readouterr().err
