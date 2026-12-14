import base64
import json
from pathlib import Path
from typing import List, Optional

import httpx
import pytest

from aigw_builder.outdated import BaseImageRow, base_image_targets, base_upgrade_tag, numeric_tag, rows_for_base_images
from aigw_builder.registry import (RegistryAuthError, RegistryClient, RegistryError, RegistryNotFound, credentials_from_file,
                                   find_credentials, split_reference, split_repository)

LTS = "registry.wso2.com/wso2-api-platform"


# ---------------------------------------------------------------------------------------------- versions


def test_numeric_tag() -> None:
    assert numeric_tag("1.2.0.37") == (1, 2, 0, 37)
    assert numeric_tag("2026.09.24") == (2026, 9, 24)
    assert numeric_tag("v1.2.1") == (1, 2, 1)
    for tag in ("latest", "1.2.0-2026-12-09", "1.2.0-rc1", "1", "1.2.0.15-snapshot"):
        assert numeric_tag(tag) is None


def test_targets_three_part_tags() -> None:
    tags = ["1.2.0", "1.2.1", "1.2.3", "1.3.0", "1.4.2", "2026.09.24", "latest", "1.2.4-rc1"]
    assert base_image_targets("1.2.1", tags) == {"patch": "1.2.3", "minor": "1.4.2", "latest": "2026.09.24"}
    assert base_image_targets("2026.09.24", tags) == {"patch": None, "minor": None, "latest": None}


def test_targets_lts_four_part_tags_ignore_other_schemes() -> None:
    tags = ["1.2.0.27", "1.2.0.37", "1.2.0.40", "1.2.1.3", "1.3.0.1", "1.2.1", "2026.10.0"]
    # patch = same first two parts; 3-part tags are a different scheme and never compared
    assert base_image_targets("1.2.0.37", tags) == {"patch": "1.2.1.3", "minor": "1.3.0.1", "latest": "1.3.0.1"}


def test_targets_sts_calendar_tags() -> None:
    tags = ["2026.10.0", "2026.10.2", "2026.11.0", "2027.1.0"]
    assert base_image_targets("2026.10.0", tags) == {"patch": "2026.10.2", "minor": "2026.11.0", "latest": "2027.1.0"}


def test_base_row_status() -> None:
    assert BaseImageRow("runtime", "r", "1.2.1", patch="1.2.3", minor="1.2.3", latest="1.2.3", tags=["x"]).status == "patch"
    assert BaseImageRow("runtime", "r", "1.2.1", minor="1.3.0", latest="1.3.0", tags=["x"]).status == "minor"
    assert BaseImageRow("runtime", "r", "1.2.1", latest="2026.09.24", tags=["x"]).status == "major"
    assert BaseImageRow("runtime", "r", "1.2.1", tags=["1.2.1"]).status == "up to date"
    assert BaseImageRow("runtime", "r", "1.2.1", note="cannot list tags").status == "unknown"
    assert BaseImageRow("runtime", "r", "1.2.0-x", note="not numeric").status == "unknown"
    assert "tags" not in BaseImageRow("runtime", "r", "1.2.1", tags=["1.2.1"]).to_dict()


# ---------------------------------------------------------------------------------------------- rows


def test_rows_for_base_images_lists_each_repository_once() -> None:
    calls: List[str] = []

    def list_tags(repo: str) -> List[str]:
        calls.append(repo)
        return {"builder": ["1.2.0.37", "1.2.0.40"], "controller": ["1.2.0.37", "1.2.0.40", "1.2.0.41"],
                "runtime": ["1.2.0.37"]}[repo.rsplit("-", 1)[1]]

    images = {c: f"{LTS}/gateway-{c}:1.2.0.37" for c in ("builder", "controller", "runtime")}
    rows = {r.component: r for r in rows_for_base_images(images, list_tags)}
    assert len(calls) == 3
    assert rows["controller"].patch == "1.2.0.41" and rows["controller"].status == "patch"
    assert rows["runtime"].status == "up to date"
    # --base moves all three to one tag: suggest the newest tag every image has, not the controller's own newest
    assert base_upgrade_tag(list(rows.values())) is None
    rows["runtime"].tags.append("1.2.0.41")
    rows["builder"].tags.append("1.2.0.41")
    assert base_upgrade_tag(list(rows.values())) == "1.2.0.41"


def test_rows_for_base_images_notes() -> None:
    def list_tags(repo: str) -> List[str]:
        if "wso2" in repo:
            raise RegistryAuthError("not logged in")
        raise RegistryNotFound(repo)

    rows = rows_for_base_images({
        "builder": f"{LTS}/gateway-builder:1.2.0.37",
        "controller": "localhost/gateway-controller:1.2.0",
        "runtime": "ghcr.io/x/gateway-runtime@sha256:abc",
    }, list_tags, "podman")
    by = {r.component: r for r in rows}
    assert "run `podman login registry.wso2.com`" in by["builder"].note and by["builder"].status == "unknown"
    assert by["controller"].note == "local image; not checked"
    assert by["runtime"].note.startswith("pinned by digest")

    rows = rows_for_base_images({"controller": "ghcr.io/x/gateway-controller:1.2.0-2026-12-09"}, list_tags)
    assert "not a numeric version" in rows[0].note


# ---------------------------------------------------------------------------------------------- references


def test_split_repository_and_reference() -> None:
    assert split_repository("ghcr.io/wso2/api-platform/gateway-runtime") == ("ghcr.io", "wso2/api-platform/gateway-runtime")
    assert split_repository("localhost:5000/a") == ("localhost:5000", "a")
    assert split_repository("ubuntu") == ("docker.io", "library/ubuntu")
    assert split_repository("acme/gw") == ("docker.io", "acme/gw")
    assert split_reference("host:5000/a/b:1.0") == ("host:5000/a/b", "1.0")
    assert split_reference("host:5000/a/b") == ("host:5000/a/b", None)
    assert split_reference("a/b:1.0@sha256:abc") == ("a/b", None)


# ---------------------------------------------------------------------------------------------- credentials


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def test_credentials_inline_auth_and_namespace_scope() -> None:
    config = {"auths": {
        "https://registry.wso2.com": {"auth": _b64("user:pw")},
        "registry.wso2.com/wso2-api-platform/sts": {"auth": _b64("sts-user:sts-pw")},
        "ghcr.io": {},
    }}
    no_helper = lambda helper, server: None  # noqa: E731
    assert credentials_from_file(config, "registry.wso2.com", "wso2-api-platform/gateway-runtime", no_helper) == ("user", "pw")
    assert credentials_from_file(config, "registry.wso2.com", "wso2-api-platform/sts/gateway-runtime", no_helper) == \
        ("sts-user", "sts-pw")
    assert credentials_from_file(config, "ghcr.io", "wso2/x", no_helper) is None


def test_credentials_helpers_take_precedence() -> None:
    seen = []

    def helper(name: str, server: str) -> Optional[tuple]:
        seen.append((name, server))
        return ("u", f"{name}-secret") if name != "desktop" else None

    config = {"credsStore": "desktop", "credHelpers": {"registry.wso2.com": "wso2"},
              "auths": {"registry.wso2.com": {"auth": _b64("inline:pw")}, "docker.io": {"auth": _b64("hub:pw")}}}
    assert credentials_from_file(config, "registry.wso2.com", "p/x", helper) == ("u", "wso2-secret")
    # the default store has no login for Docker Hub: fall back to the inline entry
    assert credentials_from_file(config, "docker.io", "library/x", helper) == ("hub", "pw")
    assert ("desktop", "https://index.docker.io/v1/") in seen


def test_find_credentials_reads_files_in_order(tmp_path: Path) -> None:
    podman = tmp_path / "auth.json"
    docker = tmp_path / "config.json"
    podman.write_text(json.dumps({"auths": {"ghcr.io": {"auth": _b64("p:1")}}}))
    docker.write_text(json.dumps({"auths": {"ghcr.io": {"auth": _b64("d:2")},
                                            "registry.wso2.com": {"auth": _b64("d:3")}}}))
    files = [tmp_path / "missing.json", podman, docker]
    assert find_credentials("ghcr.io/a/b", "podman", files) == ("p", "1")
    assert find_credentials("registry.wso2.com/a/b", "podman", files) == ("d", "3")
    assert find_credentials("quay.io/a/b", "podman", files) is None


# ---------------------------------------------------------------------------------------------- registry API


def _registry(handler) -> RegistryClient:
    return RegistryClient(credentials=lambda repo: ("user", "pw") if "wso2.com" in repo else None,
                          transport=httpx.MockTransport(handler))


def test_list_tags_anonymous_bearer_with_pagination() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/token":
            assert "authorization" not in req.headers
            assert req.url.params["scope"] == "repository:wso2/api-platform/gateway-runtime:pull"
            return httpx.Response(200, json={"token": "t0k"})
        if req.headers.get("authorization") != "Bearer t0k":
            return httpx.Response(401, headers={"www-authenticate":
                                                'Bearer realm="https://ghcr.io/token",service="ghcr.io"'})
        if req.url.params.get("last"):
            return httpx.Response(200, json={"tags": ["1.2.1"]})
        return httpx.Response(200, json={"tags": ["1.2.0"]}, headers={
            "link": '</v2/wso2/api-platform/gateway-runtime/tags/list?n=1000&last=1.2.0>; rel="next"'})

    with _registry(handler) as reg:
        assert reg.list_tags("ghcr.io/wso2/api-platform/gateway-runtime") == ["1.2.0", "1.2.1"]


def test_list_tags_sends_login_to_https_token_service_only() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/service/token":
            assert req.headers["authorization"] == "Basic " + _b64("user:pw")
            return httpx.Response(200, json={"access_token": "abc"})
        if req.headers.get("authorization") == "Bearer abc":
            return httpx.Response(200, json={"tags": ["1.2.0.37", "1.2.0.40"]})
        return httpx.Response(401, headers={"www-authenticate":
                                            'Bearer realm="https://registry.wso2.com/service/token",service="harbor"'})

    with _registry(handler) as reg:
        assert reg.list_tags(f"{LTS}/gateway-runtime") == ["1.2.0.37", "1.2.0.40"]

    def http_realm(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/token":
            assert "authorization" not in req.headers  # never in clear text
            return httpx.Response(401)
        return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="http://registry.wso2.com/token"'})

    with _registry(http_realm) as reg, pytest.raises(RegistryAuthError, match="not logged in"):
        reg.list_tags(f"{LTS}/gateway-runtime")


def test_list_tags_errors() -> None:
    def refused(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/token":
            return httpx.Response(401)
        return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="https://registry.wso2.com/token"'})

    with _registry(refused) as reg, pytest.raises(RegistryAuthError, match="login refused"):
        reg.list_tags(f"{LTS}/gateway-runtime")

    with _registry(lambda req: httpx.Response(404)) as reg, pytest.raises(RegistryNotFound):
        reg.list_tags("ghcr.io/x/missing")

    def basic(req: httpx.Request) -> httpx.Response:
        if req.headers.get("authorization", "").startswith("Basic "):
            return httpx.Response(200, json={"tags": ["1.0.0"]})
        return httpx.Response(401, headers={"www-authenticate": 'Basic realm="r"'})

    with _registry(basic) as reg:
        assert reg.list_tags("my.wso2.com/a") == ["1.0.0"]
        with pytest.raises(RegistryAuthError, match="not logged in"):
            reg.list_tags("other.example.com/a")


# ---------------------------------------------------------------------------------------------- CLI


def test_cli_outdated_reports_base_images(monkeypatch, resolver) -> None:
    from contextlib import nullcontext

    from typer.testing import CliRunner

    from aigw_builder import cli
    from aigw_builder.image_inspect import ImageInventory, InstalledPolicy

    image = "localhost/gw-gateway-controller:1.2.0.37"
    inv = ImageInventory(image, "/app/build-manifest.yaml", [InstalledPolicy("cors", "v1.0.1", "go")])
    tags = ["1.2.0.37", "1.2.0.41", "1.3.0.2", "1.2.1"]

    class FakeRegistry:
        def __init__(self, credentials=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def list_tags(self, repo: str) -> List[str]:
            return tags

    monkeypatch.setattr(cli, "_hub", lambda: nullcontext(resolver.hub))
    monkeypatch.setattr(cli, "Resolver", lambda hub: resolver)
    monkeypatch.setattr(cli, "inspect_image", lambda image, pull=True: inv)
    monkeypatch.setattr(cli, "recorded_base_images",
                        lambda image: {c: f"{LTS}/gateway-{c}:1.2.0.37" for c in ("builder", "controller", "runtime")})
    monkeypatch.setattr(cli, "RegistryClient", FakeRegistry)
    runner = CliRunner()

    doc = json.loads(runner.invoke(cli.app, ["outdated", image, "--json", "--no-new"]).output)
    assert [(r["component"], r["patch"], r["minor"], r["status"]) for r in doc["base_images"]] == \
        [(c, "1.2.0.41", "1.3.0.2", "minor") for c in ("builder", "controller", "runtime")]

    out = " ".join(runner.invoke(cli.app, ["outdated", image, "--no-new"]).output.split())  # undo Rich's wrapping
    assert "Base images: 3 of 3 outdated" in out
    assert f"upgrade --from {image} --tag <new tag> --base 1.3.0.2" in out

    tags[:] = ["1.2.0.37"]
    out = runner.invoke(cli.app, ["outdated", image, "--no-new"]).output
    assert "Base images are up to date" in out
    doc = json.loads(runner.invoke(cli.app, ["outdated", image, "--json", "--no-base-images"]).output)
    assert "base_images" not in doc


def test_list_tags_uses_own_user_agent_and_reports_firewall_403() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["user-agent"].startswith("aigw-builder/")  # Cloudflare challenges python-httpx's
        return httpx.Response(403, text="<html>Just a moment...</html>")

    with _registry(handler) as reg, pytest.raises(RegistryError, match="without asking for a login") as exc:
        reg.list_tags(f"{LTS}/gateway-runtime")
    assert not isinstance(exc.value, RegistryAuthError)
