from pathlib import Path

import pytest

from aigw_builder.builder import BuildError, check_platform, target_arch
from aigw_builder.config import parse_config


def _cfg(tmp_path: Path, **output):
    return parse_config({"gateway": {"version": "1.1.0"}, "output": output}, tmp_path / "aigw.yaml")


def test_no_platform_is_fine(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    check_platform(cfg)
    assert target_arch(cfg) is None


def test_single_platform_needs_no_push(tmp_path: Path) -> None:
    # The builder cross-compiles with TARGETARCH and the images are built with --platform, so any supported
    # architecture works, locally.
    for platform in ("linux/amd64", "linux/arm64", " linux/amd64 "):
        cfg = _cfg(tmp_path, platform=platform)
        check_platform(cfg)
        assert cfg.output.platform == platform.strip()


def test_multi_and_unsupported_platforms_rejected(tmp_path: Path) -> None:
    with pytest.raises(BuildError, match="multi-platform"):
        check_platform(_cfg(tmp_path, platform="linux/amd64,linux/arm64"))
    for bad in ("linux/arm/v7", "windows/amd64", "amd64", "linux/s390x"):
        with pytest.raises(BuildError, match="must be one of"):
            check_platform(_cfg(tmp_path, platform=bad))
