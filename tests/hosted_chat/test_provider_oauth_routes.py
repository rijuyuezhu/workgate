"""HTTP route tests for /api/ui/chat/providers/plugins administration."""

from pathlib import Path
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.testclient import TestClient

from workgate_chat.hosted_chat.http import providers as mod
from workgate_control.oauth.core.scopes import (
    SCOPE_SHELL_READ,
    SCOPE_SHELL_WRITE,
)

ACME = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "provider_plugins"
    / "acme.mjs"
)


def _make_client(
    tmp_path: Path,
    monkeypatch,
    *,
    owner: str = "local-user",
    scopes: set[str] | None = None,
) -> TestClient:
    granted = scopes if scopes is not None else {SCOPE_SHELL_WRITE}
    principal = SimpleNamespace(owner=owner, scopes=granted, check=lambda: None)
    monkeypatch.setattr(mod, "_principal", lambda _rt, _req: principal)
    runtime = SimpleNamespace(
        config=SimpleNamespace(state_dir=tmp_path),
        generation_supervisor=SimpleNamespace(wake_cleanup=lambda: None),
    )
    app = Starlette(routes=mod.hosted_chat_provider_routes(runtime))  # type: ignore[arg-type]
    return TestClient(app)


def test_plugin_routes_get_install_connect_and_remove(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", raising=False)
    monkeypatch.delenv(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST", raising=False
    )
    client = _make_client(tmp_path, monkeypatch)

    res = client.get("/api/ui/chat/providers/plugins")
    assert res.status_code == 200
    assert res.json() == {"plugins": [], "installed": {}}

    inst = client.post(
        "/api/ui/chat/providers/plugins",
        json={"action": "install", "source": str(ACME)},
    )
    assert inst.status_code == 200
    plugin_id = inst.json()["plugin"]
    assert plugin_id in inst.json()["plugins"]

    bad = client.post(
        "/api/ui/chat/providers/plugins", json={"action": "unknown"}
    )
    assert bad.status_code == 400

    rem = client.post(
        "/api/ui/chat/providers/plugins",
        json={"action": "remove", "plugin": plugin_id},
    )
    assert rem.status_code == 200
    assert rem.json()["plugins"] == []


def test_plugin_routes_reject_non_admin(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(
        tmp_path, monkeypatch, owner="other", scopes={SCOPE_SHELL_READ}
    )
    assert client.get("/api/ui/chat/providers/plugins").status_code == 403
    assert (
        client.post(
            "/api/ui/chat/providers/plugins", json={"action": "install"}
        ).status_code
        == 403
    )
