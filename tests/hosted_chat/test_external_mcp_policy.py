"""Owner-scoped preferences and non-widening Agent MCP ceilings."""

import pytest
from starlette.testclient import TestClient

from tests.support.hosted_chat_http import provider, runtime_for
from workgate.control.http.app import build_http_app
from workgate.hosted_chat.agents import AgentRepository
from workgate.hosted_chat.database import SQLiteDatabase
from workgate.hosted_chat.external_mcp_policy import (
    effective_mcp_servers,
    validate_mcp_servers,
)
from workgate.hosted_chat.storage import WorkspaceRepository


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
        }
        assert client.put(
            global_url, json={"mcpServers": ["研究"], "mcp": False}
        ).json() == {"web": True, "mcp": False, "mcpServers": ["研究"]}
        assert client.put(
            chat_url, json={"mcp": True, "mcpServers": []}
        ).json() == {"web": True, "mcp": True, "mcpServers": []}
        assert client.put(chat_url, json={"web": False}).json() == {
            "web": False,
            "mcp": True,
            "mcpServers": [],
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
