import base64
import hashlib

from starlette.applications import Starlette
from starlette.testclient import TestClient

from workgate_chat.hosted_chat.http.workspace_assets import (
    workspace_asset_routes,
)


def test_workspace_assets_are_isolated(tmp_path):
    script = "\nwindow.example = true;\n"
    (tmp_path / "index.html").write_text(
        '<base href="/" /><script>'
        + script
        + '</script><script src="./assets/main.js"></script>'
    )
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/main.js").write_text("export {};")
    (tmp_path / "manifest.webmanifest").write_text('{"scope":"./"}')
    (tmp_path / "WORKGATE_PORT.md").write_text("internal")
    client = TestClient(
        Starlette(
            routes=workspace_asset_routes("/human/ui", asset_dir=tmp_path)
        )
    )
    prefix = "/human/ui/chat"
    assert (
        client.get(prefix, follow_redirects=False).headers["location"]
        == prefix + "/"
    )
    for page in ("/", "/c/new", "/skills/example/edit", "/oauth/success"):
        response = client.get(prefix + page)
        assert response.status_code == 200
        assert f'<base href="{prefix}/" />' in response.text
        digest = base64.b64encode(
            hashlib.sha256(script.encode()).digest()
        ).decode()
        assert (
            f"'sha256-{digest}'" in response.headers["content-security-policy"]
        )
        assert response.headers["cache-control"] == "no-store"
    response = client.get(prefix + "/assets/main.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/javascript")
    assert (
        client.get(prefix + "/manifest.webmanifest")
        .headers["content-type"]
        .startswith("application/manifest+json")
    )
    for path in (
        "/api/test",
        "/WORKGATE_PORT.md",
        "/assets/%2e%2e/WORKGATE_PORT.md",
        "/assets/%5cmain.js",
        "/assets/missing.js",
    ):
        assert client.get(prefix + path).status_code == 404
    assert client.get("/human/ui/").status_code == 404


def test_missing_or_invalid_workspace_entry(tmp_path):
    client = TestClient(
        Starlette(routes=workspace_asset_routes("/ui", asset_dir=tmp_path))
    )
    assert client.get("/ui/chat/").status_code == 503
    (tmp_path / "index.html").write_text("<html></html>")
    assert client.get("/ui/chat/").status_code == 503


def test_workspace_asset_symlink_cannot_escape(tmp_path):
    outside = tmp_path / "outside.js"
    outside.write_text("private")
    root = tmp_path / "bundle"
    (root / "assets").mkdir(parents=True)
    try:
        (root / "assets/link.js").symlink_to(outside)
    except OSError:
        return  # Windows may disallow symlinks.
    client = TestClient(
        Starlette(routes=workspace_asset_routes("/ui", asset_dir=root))
    )
    assert client.get("/ui/chat/assets/link.js").status_code == 404
