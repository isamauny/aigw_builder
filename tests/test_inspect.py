import json
from contextlib import contextmanager
from pathlib import Path

from typer.testing import CliRunner

from aigw_builder import cli, image_inspect
from aigw_builder.image_inspect import BASE_IMAGE_LABEL, ImageInventory, InstalledPolicy, inspect_image

MANIFEST = "policies:\n  - name: cors\n    gomodule: github.com/wso2/gateway-controllers/policies/cors@v1.0.1\n"


def _fake_engine(monkeypatch, labels):
    @contextmanager
    def open_image(image):
        def copy(src, dest: Path) -> bool:
            if src == image_inspect.MANIFEST_PATH:
                dest.write_text(MANIFEST)
                return True
            return False
        yield copy

    monkeypatch.setattr(image_inspect.eng, "check", lambda: None)
    monkeypatch.setattr(image_inspect.eng, "ensure_image", lambda *a, **kw: False)
    monkeypatch.setattr(image_inspect.eng, "image_labels", lambda image: labels)
    monkeypatch.setattr(image_inspect.eng, "open_image", open_image)


def test_inventory_records_the_base_image(monkeypatch) -> None:
    _fake_engine(monkeypatch, {BASE_IMAGE_LABEL: "registry.wso2.com/wso2-api-platform/gateway-controller:1.2.0.11"})
    inv = inspect_image("localhost/gw-gateway-controller:1.2.0.12")
    assert inv.base_image == "registry.wso2.com/wso2-api-platform/gateway-controller:1.2.0.11"
    assert [p.name for p in inv.policies] == ["cors"]


def test_stock_image_has_no_base_image(monkeypatch) -> None:
    _fake_engine(monkeypatch, {"org.opencontainers.image.title": "API Platform Gateway Controller"})
    assert inspect_image("ghcr.io/wso2/api-platform/gateway-controller:1.2.1").base_image is None


def test_cli_inspect_shows_the_base_image(monkeypatch) -> None:
    base = "ghcr.io/wso2/api-platform/gateway-controller:1.2.1"
    inv = ImageInventory("localhost/gw-gateway-controller:1.2.1", "/app/build-manifest.yaml",
                         [InstalledPolicy("cors", "v1.0.1", "go")], base_image=base)
    monkeypatch.setattr(cli, "inspect_image", lambda image, pull=True: inv)
    runner = CliRunner()
    out = runner.invoke(cli.app, ["inspect", inv.image]).output
    assert f"Base image {base}" in out
    doc = json.loads(runner.invoke(cli.app, ["inspect", inv.image, "--json"]).output)
    assert doc["base_image"] == base
    inv.base_image = None
    assert "Base image none" in runner.invoke(cli.app, ["inspect", inv.image]).output
