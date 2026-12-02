"""Tests for Hosted Chat provider ChatGPT OAuth onboarding HTTP routes (G6)."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

from starlette.applications import Starlette
from starlette.testclient import TestClient

from workgate.control.http import hosted_chat_providers as mod
from workgate.oauth.core.scopes import SCOPE_SHELL_WRITE


def _make_app(
    tmp_path,
    *,
    owner="local-user",
    scopes=(SCOPE_SHELL_WRITE,),
    public_base_url=None,
):
    runtime = SimpleNamespace(
        config=SimpleNamespace(
            state_dir=tmp_path, public_base_url=public_base_url
        ),
        generation_supervisor=SimpleNamespace(wake_cleanup=lambda: None),
    )
    principal = SimpleNamespace(
        owner=owner,
        scopes=set(scopes),
        check=lambda: None,
    )
    app = Starlette(routes=mod.hosted_chat_provider_routes(cast(Any, runtime)))
    return app, principal


def test_oauth_start_status_callback_and_cancel(tmp_path, monkeypatch):
    mod._OAUTH_FLOWS.clear()
    app, principal = _make_app(tmp_path)
    monkeypatch.setattr(mod, "_principal", lambda runtime, request: principal)

    submitted: list[str] = []
    closed: list[bool] = []
    gate = asyncio.Event()

    async def fake_loopback(auth, host, previous):
        async def complete():
            await gate.wait()
            return {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_at": 9999999999,
            }

        def submit(raw: str):
            submitted.append(raw)
            gate.set()

        def close():
            closed.append(True)

        return (
            "https://auth.openai.com/oauth/authorize?state=s1",
            complete,
            submit,
            close,
        )

    async def fake_save_account(
        repo, method, name, credentials, *, original=None
    ):
        return {"name": name, "auth_method": method}

    monkeypatch.setattr(mod, "loopback", fake_loopback)
    monkeypatch.setattr(mod, "save_account", fake_save_account)

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.post(
            "/api/ui/chat/providers/oauth/start",
            json={
                "method": "chatgpt",
                "name": "Codex",
                "reauthorize": False,
                "manual": False,
            },
        )
        assert res.status_code == 200
        body = res.json()
        flow = body["flow"]
        assert body["manual"] is False
        assert body["authorization_url"].startswith("https://auth.openai.com/")

        st1 = client.get(f"/api/ui/chat/providers/oauth/status?flow={flow}")
        assert st1.status_code == 200
        assert st1.json()["status"] == "pending"

        cb = client.post(
            f"/api/ui/chat/providers/oauth/status?flow={flow}",
            json={
                "callback_url": "http://127.0.0.1:1455/auth/callback?code=c&state=s1"
            },
        )
        assert cb.status_code == 200
        assert submitted == [
            "http://127.0.0.1:1455/auth/callback?code=c&state=s1"
        ]

        cancel = client.delete(
            f"/api/ui/chat/providers/oauth/status?flow={flow}"
        )
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "cancelled"
        assert (
            client.get(
                f"/api/ui/chat/providers/oauth/status?flow={flow}"
            ).status_code
            == 404
        )


def test_oauth_start_rejects_non_admin_and_remote_http(tmp_path, monkeypatch):
    mod._OAUTH_FLOWS.clear()
    app, non_admin = _make_app(tmp_path, owner="alice", scopes=())
    monkeypatch.setattr(mod, "_principal", lambda runtime, request: non_admin)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert (
            client.post(
                "/api/ui/chat/providers/oauth/start",
                json={"method": "chatgpt", "name": "Codex"},
            ).status_code
            == 403
        )

    app2, admin = _make_app(tmp_path, public_base_url=None)
    monkeypatch.setattr(mod, "_principal", lambda runtime, request: admin)
    with TestClient(app2, base_url="http://remote.example.com") as client:
        res = client.post(
            "/api/ui/chat/providers/oauth/start",
            json={"method": "chatgpt", "name": "Codex"},
        )
        assert res.status_code == 400
        assert "HTTPS" in res.json()["error"]
