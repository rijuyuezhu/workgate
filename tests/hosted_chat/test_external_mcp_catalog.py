"""Tests for actor-scoped external Control HTTP MCP discovery and schema catalog."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.support.hosted_chat_http import provider, runtime_for

from workgate_chat.hosted_chat.control_host.external_mcp import (
    EXTERNAL_MCP_CALL_TOOL,
    EXTERNAL_MCP_READ_TOOLS,
    eligible_control_servers,
    execute_external_mcp_read,
    external_mcp_definitions,
    validate_external_mcp_call,
)
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.providers.provider_common import ModelToolCall
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)


def _setup(tmp_path):
    runtime = runtime_for(tmp_path)
    db = provider(runtime)
    root = tmp_path / "agent"
    root.mkdir()
    (root / "config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "alpha": {
                        "type": "http",
                        "url": "https://alpha.invalid/mcp",
                        "enabled": True,
                    },
                    "beta": {
                        "type": "http",
                        "url": "https://beta.invalid/mcp",
                        "enabled": True,
                    },
                    "local": {"type": "stdio", "command": "must-not-run"},
                }
            }
        ),
        encoding="utf-8",
    )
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
    lease = ActorLease.claim(db, "local-user", "run")
    assert lease is not None
    return runtime, db, DurableTaskRepository(db), lease


def test_external_mcp_definitions_gate_on_scope_and_selection(tmp_path):
    runtime, db, ledger, lease = _setup(tmp_path)

    assert (
        external_mcp_definitions(
            runtime, ledger, lease, scopes=set(), expires=None
        )
        == []
    )
    read_defs = external_mcp_definitions(
        runtime,
        ledger,
        lease,
        scopes={"shell:read"},
        expires=None,
        include_execute=True,
    )
    assert {d["function"]["name"] for d in read_defs} == EXTERNAL_MCP_READ_TOOLS
    for item in read_defs:
        assert "session_id" not in item["function"]["parameters"].get(
            "properties", {}
        )

    exec_defs = external_mcp_definitions(
        runtime,
        ledger,
        lease,
        scopes={"shell:read", "shell:write", "shell:execute"},
        expires=None,
        include_execute=True,
    )
    assert {d["function"]["name"] for d in exec_defs} == (
        EXTERNAL_MCP_READ_TOOLS | {EXTERNAL_MCP_CALL_TOOL}
    )

    WorkspaceRepository(db).save_setting(
        "local-user", "conversation.permissions.chat", {"mcp": False}
    )
    assert (
        external_mcp_definitions(
            runtime,
            ledger,
            lease,
            scopes={"shell:read", "shell:write", "shell:execute"},
            expires=None,
            include_execute=True,
        )
        == []
    )

    other_runtime = runtime_for(tmp_path / "other")
    with pytest.raises(PermissionError):
        external_mcp_definitions(
            other_runtime,
            ledger,
            lease,
            scopes={"shell:read"},
            expires=None,
        )


def test_validate_external_mcp_call_enforces_strict_schema():
    assert (
        validate_external_mcp_call(
            ModelToolCall("c1", "list_agent_mcp_servers", {})
        )
        == {}
    )
    assert validate_external_mcp_call(
        ModelToolCall(
            "c2",
            "search_agent_mcp_tools",
            {"query": "issue", "server": "alpha", "limit": 5, "refresh": True},
        )
    ) == {"query": "issue", "server": "alpha", "limit": 5, "refresh": True}
    assert validate_external_mcp_call(
        ModelToolCall(
            "c3",
            "inspect_agent_mcp_tool",
            {"server": "alpha", "tool": "get_issue"},
        )
    ) == {"server": "alpha", "tool": "get_issue"}
    assert validate_external_mcp_call(
        ModelToolCall(
            "c4",
            "call_agent_mcp_tool",
            {"server": "alpha", "tool": "get_issue", "args": {"id": 1}},
        )
    ) == {"server": "alpha", "tool": "get_issue", "args": {"id": 1}}

    with pytest.raises(ValueError):
        validate_external_mcp_call(
            ModelToolCall("c5", "search_agent_mcp_tools", {"session_id": "s1"})
        )
    with pytest.raises(ValueError):
        validate_external_mcp_call(ModelToolCall("c6", "unknown_mcp_tool", {}))
    with pytest.raises(ValueError):
        validate_external_mcp_call(
            ModelToolCall("c7", "list_agent_mcp_servers", "not-a-dict")  # type: ignore[arg-type]
        )


@pytest.mark.anyio
async def test_execute_external_mcp_read_filters_servers_and_handles_revocation(
    tmp_path,
):
    runtime, db, ledger, lease = _setup(tmp_path)
    WorkspaceRepository(db).save_setting(
        "local-user",
        "conversation.permissions.chat",
        {"mcpServers": ["alpha"]},
    )

    probed_servers: list[str | None] = []
    revoke_during_call = False

    async def fake_search_tools(
        query: str = "",
        *,
        session_id: str | None = None,
        server: str | None = None,
        limit: int = 20,
        refresh: bool = False,
    ):
        assert session_id is None
        probed_servers.append(server)
        if revoke_during_call:
            WorkspaceRepository(db).save_setting(
                "local-user", "conversation.permissions.chat", {"mcp": False}
            )
        return {
            "tools": [
                {"server": server, "tool": "t1", "description": f"q={query}"},
                {"server": server, "tool": "t2", "description": "second"},
            ],
            "truncated": False,
        }

    async def fake_inspect_tool(
        server: str, tool: str, *, session_id: str | None = None
    ):
        assert session_id is None
        if revoke_during_call:
            WorkspaceRepository(db).save_setting(
                "local-user", "conversation.permissions.chat", {"mcp": False}
            )
        return {
            "server": server,
            "tool": tool,
            "inputSchema": {"type": "object"},
        }

    runtime.agent_bridge = SimpleNamespace(  # type: ignore[assignment]
        search_tools=fake_search_tools,
        inspect_tool=fake_inspect_tool,
    )

    listed = await execute_external_mcp_read(
        runtime,
        ledger,
        lease,
        ModelToolCall("r1", "list_agent_mcp_servers", {}),
        scopes={"shell:read"},
        expires=None,
    )
    assert listed["structuredContent"] == {
        "servers": [{"name": "alpha", "plane": "control", "enabled": True}]
    }

    searched = await execute_external_mcp_read(
        runtime,
        ledger,
        lease,
        ModelToolCall(
            "r2", "search_agent_mcp_tools", {"query": "hi", "limit": 1}
        ),
        scopes={"shell:read"},
        expires=None,
    )
    assert probed_servers == ["alpha"]
    assert searched["structuredContent"] == {
        "tools": [{"server": "alpha", "tool": "t1", "description": "q=hi"}],
        "truncated": True,
    }

    inspected = await execute_external_mcp_read(
        runtime,
        ledger,
        lease,
        ModelToolCall(
            "r3", "inspect_agent_mcp_tool", {"server": "alpha", "tool": "t1"}
        ),
        scopes={"shell:read"},
        expires=None,
    )
    assert inspected["structuredContent"]["tool"] == "t1"

    # Non-eligible servers are denied without probing
    with pytest.raises(PermissionError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall("r4", "search_agent_mcp_tools", {"server": "beta"}),
            scopes={"shell:read"},
            expires=None,
        )
    with pytest.raises(PermissionError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall(
                "r5", "inspect_agent_mcp_tool", {"server": "beta", "tool": "t1"}
            ),
            scopes={"shell:read"},
            expires=None,
        )
    assert probed_servers == ["alpha"]

    # Reject call_agent_mcp_tool on read-only path
    with pytest.raises(ValueError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall(
                "r6", "call_agent_mcp_tool", {"server": "alpha", "tool": "t1"}
            ),
            scopes={"shell:read"},
            expires=None,
        )

    # In-flight revocation fails closed on both search and inspect
    revoke_during_call = True
    with pytest.raises(PermissionError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall("r7", "search_agent_mcp_tools", {"server": "alpha"}),
            scopes={"shell:read"},
            expires=None,
        )

    WorkspaceRepository(db).save_setting(
        "local-user",
        "conversation.permissions.chat",
        {"mcp": True, "mcpServers": ["alpha"]},
    )
    assert eligible_control_servers(
        runtime,
        ledger,
        lease,
        scopes={"shell:read"},
        expires=None,
        operation="read",
    ) == {"alpha"}
    with pytest.raises(PermissionError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall(
                "r8",
                "inspect_agent_mcp_tool",
                {"server": "alpha", "tool": "t1"},
            ),
            scopes={"shell:read"},
            expires=None,
        )

    # Empty selection fails closed
    with pytest.raises(PermissionError):
        await execute_external_mcp_read(
            runtime,
            ledger,
            lease,
            ModelToolCall("r9", "list_agent_mcp_servers", {}),
            scopes={"shell:read"},
            expires=None,
        )
