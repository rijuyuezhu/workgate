"""Owner-scoped preferences and non-widening Agent MCP ceilings."""

import json
from dataclasses import replace

import httpx
import pytest
from starlette.testclient import TestClient
from tests.support.hosted_chat_http import provider, runtime_for

from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.control_host.external_mcp import (
    eligible_control_servers,
)
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)
from workgate_chat.hosted_chat.tools.external_mcp_policy import (
    effective_mcp_servers,
    validate_mcp_servers,
)
from workgate_control.control.execution_context import control_execution_context
from workgate_control.control.http.app import build_http_app
from workgate_control.oauth.core.urls import resource_url
from workgate_control.oauth.protocol.token_codec import issue_access_token


@pytest.mark.parametrize(
    "invalid",
    [
        True,
        "server",
        {},
        [True],
        [""],
        ["  "],
        ["a", "a"],
        ["a\n"],
        ["a" * 129],
        [str(n) for n in range(129)],
    ],
)
def test_invalid_server_selection(invalid):
    with pytest.raises(ValueError, match="Invalid external MCP"):
        validate_mcp_servers(invalid)


def test_exact_selection_and_revision_ceiling(tmp_path):
    db = SQLiteDatabase(tmp_path)
    repo = WorkspaceRepository(db)
    agents = AgentRepository(db)
    root = agents.create(
        "alice",
        {
            "provider": "test",
            "model": "test",
            "mcp_servers": ["alpha", "研究", "beta"],
        },
    )
    child = agents.create(
        "alice",
        {"provider": "test", "model": "test", "mcp_servers": ["研究", "gamma"]},
    )
    cid = repo.create_conversation("alice", {})["conversationId"]

    def allowed(*chain):
        with db.read_snapshot() as conn:
            return effective_mcp_servers(conn, "alice", cid, chain)

    assert allowed(None) is None
    assert allowed(root, child) == {"研究"}
    assert agents.get("bob", root["id"]) is None
    repo.save_setting("bob", "conversation.features.global", {"mcp": False})
    repo.save_setting(
        "alice",
        "conversation.features.global",
        {"mcpServers": ["alpha", "研究"]},
    )
    assert allowed(root, child) == {"研究"}
    repo.save_setting(
        "alice", "conversation.permissions." + cid, {"mcpServers": None}
    )
    assert allowed(None) is None
    assert allowed(root, child) == {"研究"}
    assert allowed(root, {"mcp_servers": []}) == set()
    repo.save_setting(
        "alice", "conversation.permissions." + cid, {"mcp": False}
    )
    assert allowed(root, child) == set()
    repo.save_setting("alice", "conversation.permissions." + cid, {"mcp": True})
    changed = agents.update("alice", root["id"], {"mcp_servers": []})
    assert changed is not None and allowed(changed, child) == set()
    restored = agents.revert("alice", root["id"], version=1)
    assert restored is not None and restored["mcp_servers"] == [
        "alpha",
        "研究",
        "beta",
    ]
    assert allowed(restored, child) == {"研究"}
    repo.save_setting(
        "alice", "conversation.permissions." + cid, {"mcpServers": "malformed"}
    )
    with pytest.raises(ValueError, match="Invalid external MCP"):
        allowed(root, child)


def test_native_feature_http_merge_and_owner_scope(tmp_path):
    runtime = runtime_for(tmp_path)
    db = provider(runtime)
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("local-user", {})["conversationId"]
    foreign = repo.create_conversation("other", {})["conversationId"]
    repo.save_setting(
        "local-user", "conversation.features.global", {"memory": False}
    )
    with TestClient(build_http_app(runtime=runtime)) as client:
        global_url = "/api/ui/chat/settings/features"
        chat_url = f"/api/ui/chat/conversations/{cid}/features"
        assert client.get(global_url).json() == {
            "web": True,
            "mcp": True,
            "mcpServers": None,
            "memory": False,
        }
        assert client.put(
            global_url, json={"mcpServers": ["研究"], "mcp": False}
        ).json() == {
            "web": True,
            "mcp": False,
            "mcpServers": ["研究"],
            "memory": False,
        }
        assert client.put(
            chat_url, json={"mcp": True, "mcpServers": []}
        ).json() == {
            "web": True,
            "mcp": True,
            "mcpServers": [],
            "memory": False,
        }
        assert client.put(
            chat_url, json={"web": False, "memory": True}
        ).json() == {
            "web": False,
            "mcp": True,
            "mcpServers": [],
            "memory": True,
        }
        assert (
            repo.setting("local-user", "conversation.features.global")["memory"]
            is False
        )
        assert (
            client.put(chat_url, json={"mcpServers": None}).json()["mcpServers"]
            is None
        )
        assert client.put(chat_url, json={"mcp": 1}).status_code == 400
        assert (
            client.put(
                chat_url, json={"mcpServers": ["alpha", "alpha"]}
            ).status_code
            == 400
        )
        assert (
            client.put(
                f"/api/ui/chat/conversations/{foreign}/features",
                json={"mcp": True},
            ).status_code
            == 404
        )


@pytest.mark.asyncio
async def test_control_catalog_is_authenticated_and_metadata_only(tmp_path):
    runtime = runtime_for(tmp_path, auth_mode="oauth")
    root = tmp_path / "agent"
    root.mkdir()
    manifest = root / "config.json"
    manifest.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "研究": {
                        "type": "http",
                        "url": "https://private.invalid/mcp",
                    },
                    "disabled": {
                        "type": "http",
                        "enabled": False,
                        "url": "https://disabled.invalid/mcp",
                    },
                    "executor-only": {
                        "type": "stdio",
                        "command": "must-not-run",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    runtime.config = replace(
        runtime.config, agent_bridge_enabled=True, agent_config_dir=root
    )
    app = build_http_app(runtime=runtime)
    async with (
        runtime.lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        with control_execution_context(
            config=runtime.config,
            state_store=runtime.state_store,
            oauth_state=runtime.oauth_state,
        ):
            read = {
                "Authorization": "Bearer "
                + issue_access_token(
                    client_id="catalog-test",
                    scope="shell:read",
                    resource=resource_url(),
                    subject="alice",
                )
            }
            narrow = {
                "Authorization": "Bearer "
                + issue_access_token(
                    client_id="catalog-test",
                    scope="",
                    resource=resource_url(),
                    subject="alice",
                )
            }
        url = "/api/ui/chat/settings/mcp-servers"
        result = await client.get(url, params={"owner": "alice"}, headers=read)
        assert result.status_code == 200
        assert result.json() == {
            "enabled": True,
            "servers": [
                {"name": "disabled", "plane": "control", "enabled": False},
                {"name": "研究", "plane": "control", "enabled": True},
            ],
        }
        assert "private.invalid" not in result.text
        assert (
            await client.get(url, params={"owner": "bob"}, headers=read)
        ).status_code == 403
        assert (await client.get(url, headers=narrow)).status_code == 403
        assert (await client.get(url)).status_code in {401, 403}
        manifest.write_text("invalid json", encoding="utf-8")
        assert (await client.get(url, headers=read)).json() == {
            "enabled": True,
            "servers": [],
        }
        runtime.config = replace(runtime.config, agent_bridge_enabled=False)
        assert (await client.get(url, headers=read)).json() == {
            "enabled": False,
            "servers": [],
        }


def test_live_control_catalog_respects_registration_and_actor(tmp_path):
    runtime = runtime_for(tmp_path)
    db = provider(runtime)
    root = tmp_path / "agent"
    root.mkdir()
    manifest = root / "config.json"

    def register(enabled=True):
        manifest.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "alpha": {
                            "type": "http",
                            "url": "https://a.invalid/mcp",
                            "enabled": enabled,
                        },
                        "beta": {
                            "type": "http",
                            "url": "https://b.invalid/mcp",
                        },
                        "local": {"type": "stdio", "command": "must-not-run"},
                    }
                }
            ),
            encoding="utf-8",
        )

    register()
    runtime.config = replace(
        runtime.config, agent_bridge_enabled=True, agent_config_dir=root
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO conversations(id,owner) VALUES('chat','local-user')"
        )
        conn.execute(
            "INSERT INTO runs(id,conversation_id,status) VALUES('run','chat','running')"
        )
    actor = ActorLease.claim(db, "local-user", "run")
    assert actor is not None
    ledger = DurableTaskRepository(db)

    def allowed(scopes=None):
        return eligible_control_servers(
            runtime,
            ledger,
            actor,
            scopes={"shell:read"} if scopes is None else scopes,
            expires=None,
            operation="read",
        )

    assert allowed() == {"alpha", "beta"}
    WorkspaceRepository(db).save_setting(
        "local-user",
        "conversation.permissions.chat",
        {"mcpServers": ["alpha", "local", "missing"]},
    )
    assert allowed() == {"alpha"}
    register(False)
    assert allowed() == set()
    register()
    assert allowed() == {"alpha"}
    with pytest.raises(PermissionError):
        allowed(set())
    with pytest.raises(PermissionError):
        eligible_control_servers(
            runtime,
            ledger,
            actor,
            scopes={"shell:read"},
            expires=None,
            operation="execute",
        )
    runtime.config = replace(runtime.config, agent_bridge_enabled=False)
    assert allowed() == set()
    actor.release()
    with pytest.raises((PermissionError, RuntimeError)):
        allowed()
