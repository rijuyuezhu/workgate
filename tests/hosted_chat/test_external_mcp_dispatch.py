"""Tests for live external Control HTTP MCP dispatch, approval, and finite-effect receipts."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.support.hosted_chat_http import provider, runtime_for

from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
    AgentSuspended,
)
from workgate_chat.hosted_chat.approvals.approval_claims import (
    ApprovalClaimStore,
)
from workgate_chat.hosted_chat.control_host.external_mcp import (
    EXTERNAL_MCP_CALL_TOOL,
    EXTERNAL_MCP_READ_TOOLS,
    authorize_external_mcp_receipt,
    execute_external_mcp_call,
)
from workgate_chat.hosted_chat.control_host.native_tool_node import (
    NativeLoopToolNode,
)
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.graph.loop_checkpoint import OwnedLoopCheckpoint
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelToolCall,
    ProviderConfig,
)
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)
from workgate_core.agent_bridge.service import RedactedAgentMcpError
from workgate_protocol.schemas.result_models.agent import CallAgentMcpToolOutput

OWNER = "local-user"
EXEC_SCOPES = {"shell:read", "shell:write", "shell:execute"}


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
                }
            }
        ),
        encoding="utf-8",
    )
    runtime.config = replace(
        runtime.config, agent_bridge_enabled=True, agent_config_dir=root
    )
    generation, _ = GenerationStore(db).begin(
        OWNER,
        {"text": "call mcp", "model": "m"},
        native_admission={
            "scopes": sorted(EXEC_SCOPES),
            "task_machine": None,
        },
    )
    lease = ActorLease.claim(db, OWNER, generation.run_id)
    assert lease is not None
    return runtime, db, generation, DurableTaskRepository(db), lease


@pytest.mark.anyio
async def test_execute_external_mcp_call_fences_effects_and_errors(tmp_path):
    runtime, db, generation, ledger, lease = _setup(tmp_path)
    WorkspaceRepository(db).save_setting(
        OWNER,
        f"conversation.permissions.{generation.conversation_id}",
        {"mcpServers": ["alpha"]},
    )

    calls: list[tuple[str, str, dict]] = []
    fail_next = False

    async def fake_call_tool(
        server: str,
        tool: str,
        args: dict | None = None,
        session_id: str | None = None,
    ):
        assert session_id is None
        calls.append((server, tool, dict(args or {})))
        if fail_next:
            raise RedactedAgentMcpError("MCP server alpha failed safely")
        return CallAgentMcpToolOutput.model_validate(
            {
                "content": [{"type": "text", "text": f"ok:{tool}"}],
                "isError": False,
            }
        )

    runtime.agent_bridge = SimpleNamespace(call_tool=fake_call_tool)  # type: ignore[assignment]

    call = ModelToolCall(
        "call-1",
        EXTERNAL_MCP_CALL_TOOL,
        {"server": "alpha", "tool": "ping", "args": {"x": 1}},
    )
    first = await execute_external_mcp_call(
        runtime, ledger, lease, call, scopes=EXEC_SCOPES, expires=None
    )
    assert first.get("isError") is not True
    assert len(calls) == 1

    # Replaying the exact settled call returns the stored receipt without re-invoking.
    second = await execute_external_mcp_call(
        runtime, ledger, lease, call, scopes=EXEC_SCOPES, expires=None
    )
    assert second == first
    assert len(calls) == 1

    # Valid receipt passes replay authorization; mutated receipt fails closed.
    authorize_external_mcp_receipt(
        runtime, ledger, lease, call, first, scopes=EXEC_SCOPES, expires=None
    )
    with pytest.raises(PermissionError):
        authorize_external_mcp_receipt(
            runtime,
            ledger,
            lease,
            call,
            {"content": [{"type": "text", "text": "tampered"}]},
            scopes=EXEC_SCOPES,
            expires=None,
        )

    # Altered arguments on the same call_id are rejected.
    with pytest.raises(PermissionError):
        await execute_external_mcp_call(
            runtime,
            ledger,
            lease,
            ModelToolCall(
                "call-1",
                EXTERNAL_MCP_CALL_TOOL,
                {"server": "alpha", "tool": "ping", "args": {"x": 2}},
            ),
            scopes=EXEC_SCOPES,
            expires=None,
        )

    # Uncertain (unsettled) prior claim is never blindly replayed.
    uncertain = ModelToolCall(
        "call-uncertain",
        EXTERNAL_MCP_CALL_TOOL,
        {"server": "alpha", "tool": "mutate", "args": {}},
    )
    claimed, stored = ledger.external_mcp_effect(
        lease,
        uncertain,
        server="alpha",
        scopes=EXEC_SCOPES,
        expires=None,
        registered={"alpha", "beta"},
        claim=True,
    )
    assert claimed is True and stored is None
    resumed = await execute_external_mcp_call(
        runtime, ledger, lease, uncertain, scopes=EXEC_SCOPES, expires=None
    )
    assert resumed["isError"] is True
    assert "uncertain" in resumed["content"][0]["text"].lower()
    assert len(calls) == 1

    # Redacted bridge error settles as an error result.
    fail_next = True
    err_call = ModelToolCall(
        "call-err",
        EXTERNAL_MCP_CALL_TOOL,
        {"server": "alpha", "tool": "broken", "args": {}},
    )
    err_result = await execute_external_mcp_call(
        runtime, ledger, lease, err_call, scopes=EXEC_SCOPES, expires=None
    )
    assert err_result["isError"] is True
    assert "failed safely" in err_result["content"][0]["text"]

    # Non-eligible server fails closed.
    with pytest.raises(PermissionError):
        await execute_external_mcp_call(
            runtime,
            ledger,
            lease,
            ModelToolCall(
                "call-beta",
                EXTERNAL_MCP_CALL_TOOL,
                {"server": "beta", "tool": "ping"},
            ),
            scopes=EXEC_SCOPES,
            expires=None,
        )

    # Revoking selection blocks receipt replay.
    WorkspaceRepository(db).save_setting(
        OWNER,
        f"conversation.permissions.{generation.conversation_id}",
        {"mcp": False},
    )
    with pytest.raises(PermissionError):
        authorize_external_mcp_receipt(
            runtime,
            ledger,
            lease,
            call,
            first,
            scopes=EXEC_SCOPES,
            expires=None,
        )


@pytest.mark.anyio
async def test_native_tool_node_external_mcp_approval_and_replay(tmp_path):
    runtime, db, generation, ledger, lease = _setup(tmp_path)
    WorkspaceRepository(db).save_setting(
        OWNER,
        f"conversation.permissions.{generation.conversation_id}",
        {"mcpServers": ["alpha"]},
    )

    bridge_calls: list[tuple[str, str]] = []

    async def fake_search_tools(
        query: str = "",
        *,
        session_id: str | None = None,
        server: str | None = None,
        limit: int = 20,
        refresh: bool = False,
    ):
        return {
            "tools": [
                {"server": server, "tool": "deploy", "description": "run"}
            ],
            "truncated": False,
        }

    async def fake_call_tool(
        server: str,
        tool: str,
        args: dict | None = None,
        session_id: str | None = None,
    ):
        bridge_calls.append((server, tool))
        return CallAgentMcpToolOutput.model_validate(
            {
                "content": [{"type": "text", "text": "deployed"}],
                "isError": False,
            }
        )

    runtime.agent_bridge = SimpleNamespace(  # type: ignore[assignment]
        search_tools=fake_search_tools,
        call_tool=fake_call_tool,
    )

    node = NativeLoopToolNode(
        runtime,
        ledger,
        OwnedLoopCheckpoint(lease),
        allowed_tools=set(),
        scopes=EXEC_SCOPES,
        expires=None,
        task_machine=None,
        check_grant=lambda: None,
    )
    context = AgentContext(
        ProviderConfig("openai", "m", "https://model.invalid", "fake"), []
    )
    state = AgentLoopState(context, [{"role": "user", "content": "check mcp"}])
    await node.refresh_tools(state)
    advertised = {tool["function"]["name"] for tool in state.context.tools}
    assert advertised == (EXTERNAL_MCP_READ_TOOLS | {EXTERNAL_MCP_CALL_TOOL})

    # Read-only discovery executes directly in automatic approval mode.
    read_call = ModelToolCall("r1", "search_agent_mcp_tools", {"query": "dep"})
    node.preflight([read_call], state)
    state.step = state.model_turn = 1
    state.pending_calls = [read_call]
    state.tool_step_started = True
    await node.checkpoint.save(state, [read_call])
    read_out = await node.dispatch([read_call], state)
    assert '"tool":"deploy"' in read_out.messages[0]["content"]

    # call_agent_mcp_tool suspends for explicit human approval.
    exec_call = ModelToolCall(
        "e1",
        EXTERNAL_MCP_CALL_TOOL,
        {"server": "alpha", "tool": "deploy", "args": {"env": "staging"}},
    )
    node.preflight([exec_call], state)
    state.step = state.model_turn = 2
    state.pending_calls = [exec_call]
    state.tool_step_started = True
    await node.checkpoint.save(state, [exec_call])

    with pytest.raises(AgentSuspended):
        await node.dispatch([exec_call], state)
    assert bridge_calls == []

    approvals = ApprovalClaimStore(db)
    pending = approvals.pending(OWNER, generation.run_id)
    assert pending is not None
    approvals.claim(
        OWNER,
        generation.run_id,
        pending["actionId"],
        [{"tool_call_id": "e1", "decision": "approve"}],
    )
    resumed_lease = ActorLease.claim(db, OWNER, generation.run_id)
    assert resumed_lease is not None
    node = NativeLoopToolNode(
        runtime,
        ledger,
        OwnedLoopCheckpoint(resumed_lease),
        allowed_tools=set(),
        scopes=EXEC_SCOPES,
        expires=None,
        task_machine=None,
        check_grant=lambda: None,
    )
    restored = node.checkpoint.restore(context)
    assert restored is not None
    state = restored.state

    exec_out = await node.dispatch([exec_call], state)
    assert bridge_calls == [("alpha", "deploy")]
    assert "deployed" in exec_out.messages[0]["content"]

    # Re-dispatching the settled checkpoint replays the receipt without re-invoking.
    replayed = await node.dispatch([exec_call], state)
    assert bridge_calls == [("alpha", "deploy")]
    assert replayed.messages == exec_out.messages

    # Revoking MCP preference blocks subsequent receipt replay.
    WorkspaceRepository(db).save_setting(
        OWNER,
        f"conversation.permissions.{generation.conversation_id}",
        {"mcp": False},
    )
    with pytest.raises(PermissionError):
        await node.dispatch([exec_call], state)
