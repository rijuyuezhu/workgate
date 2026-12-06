"""The imported workspace uses the existing native browser security boundary."""

import httpx
import pytest
from tests.support.hosted_chat_http import runtime_for

from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_control.control.execution_context import control_execution_context
from workgate_control.control.http.app import build_http_app
from workgate_control.oauth.core.urls import resource_url
from workgate_control.oauth.protocol.token_codec import issue_access_token
from workgate_control.ui.session import (
    UI_CSRF_HEADER,
    UI_SESSION_BINDING_HEADER,
    ui_csrf_cookie_name,
)

ORIGIN = "https://workgate.example"
SESSION = "/api/ui/chat/session"
TAGS = "/api/ui/chat/tags"
BINDING = {UI_SESSION_BINDING_HEADER: "b" * 43}


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_workspace_local_session(tmp_path, enabled):
    runtime = runtime_for(tmp_path, enabled=enabled, base_url=ORIGIN)
    async with (
        runtime.lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_http_app(runtime=runtime)),
            base_url=ORIGIN,
        ) as client,
    ):
        response = await client.get(SESSION)
        if not enabled:
            assert response.status_code == 404
            return
        assert response.status_code == 200
        assert response.json()["owner"] == "local-user"
        assert response.json()["authMode"] == "none"
        assert response.json()["csrfCookieName"] == ui_csrf_cookie_name(ORIGIN)
        assert response.headers["cache-control"] == "no-store"
        assert "token" not in response.json()
        assert response.json()["memoryAvailable"] is True
        repo = WorkspaceRepository(SQLiteDatabase(runtime.config.state_dir))
        repo.save_setting("local-user", "user.memories", False)
        assert (await client.get(SESSION)).json()["memoryAvailable"] is True
        repo.save_setting(
            "local-user", "webui.memory.config", {"disabled": True}
        )
        assert (await client.get(SESSION)).json()["memoryAvailable"] is False


@pytest.mark.asyncio
async def test_workspace_cookie_session_and_csrf(tmp_path):
    runtime = runtime_for(tmp_path, auth_mode="oauth", base_url=ORIGIN)
    async with (
        runtime.lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_http_app(runtime=runtime)),
            base_url=ORIGIN,
        ) as client,
    ):
        assert (await client.get(SESSION, headers=BINDING)).status_code == 401
        with control_execution_context(
            config=runtime.config,
            state_store=runtime.state_store,
            oauth_state=runtime.oauth_state,
        ):
            bearer = issue_access_token(
                client_id="workspace-test",
                subject="alice",
                scope="shell:read",
                resource=resource_url(),
            )
        established = await client.post(
            "/api/ui/session/token",
            headers={
                **BINDING,
                "Origin": ORIGIN,
                "Authorization": "Bearer " + bearer,
            },
        )
        assert established.status_code == 200, established.text
        assert (await client.get(SESSION)).status_code == 401
        assert (
            await client.get(
                SESSION, headers={UI_SESSION_BINDING_HEADER: "x" * 43}
            )
        ).status_code == 401
        session = await client.get(SESSION, headers=BINDING)
        assert session.status_code == 200, session.text
        assert session.json() == {
            "memoryAvailable": True,
            "owner": "alice",
            "scopes": ["shell:read"],
            "authMode": "oauth",
            "nativeUiPath": runtime.config.ui_path,
            "csrfCookieName": ui_csrf_cookie_name(ORIGIN),
        }
        assert bearer not in session.text
        assert (
            await client.post(
                TAGS,
                json={"tag": "denied"},
                headers={**BINDING, "Origin": ORIGIN},
            )
        ).status_code == 403
        csrf = client.cookies[session.json()["csrfCookieName"]]
        headers = {**BINDING, UI_CSRF_HEADER: csrf, "Origin": ORIGIN}
        assert (
            await client.post(
                TAGS,
                json={"tag": "denied"},
                headers={**headers, "Origin": "https://foreign.example"},
            )
        ).status_code == 403
        assert (
            await client.post(TAGS, json={"tag": "allowed"}, headers=headers)
        ).status_code == 201
        assert (await client.get(TAGS, headers=BINDING)).json()[0][
            "tag"
        ] == "allowed"
        assert (
            await client.post("/api/ui/session/logout", headers=headers)
        ).status_code == 200
        assert (await client.get(SESSION, headers=BINDING)).status_code == 401
