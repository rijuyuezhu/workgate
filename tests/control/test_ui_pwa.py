"""Minimal Control WebUI PWA manifest and icon contract tests (E2/#406)."""

from starlette.testclient import TestClient
from tests.support.hosted_chat_http import runtime_for

from workgate_control.control.http.app import build_http_app


def test_control_webui_serves_manifest_and_icon_without_service_worker(
    tmp_path,
):
    runtime = runtime_for(tmp_path)
    app = build_http_app(runtime=runtime)
    client = TestClient(app)

    index = client.get("/ui/")
    assert index.status_code == 200
    assert '<link rel="manifest" href="/ui/manifest.webmanifest">' in index.text
    assert (
        '<link rel="icon" href="/ui/assets/icon.svg" type="image/svg+xml">'
        in index.text
    )
    assert "serviceWorker" not in index.text

    manifest = client.get("/ui/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith(
        "application/manifest+json"
    )
    assert manifest.headers["cache-control"] == "no-cache"
    data = manifest.json()
    assert data["name"] == "Workgate"
    assert data["start_url"] == "/ui/"
    assert data["scope"] == "/ui/"
    assert data["display"] == "standalone"
    assert data["icons"] == [
        {
            "src": "/ui/assets/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
        }
    ]

    icon = client.get("/ui/assets/icon.svg")
    assert icon.status_code == 200
    assert "image/svg+xml" in icon.headers["content-type"]
    assert "<svg" in icon.text
