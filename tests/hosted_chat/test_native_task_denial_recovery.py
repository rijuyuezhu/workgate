"""Regression tests for recoverable pre-dispatch native task ownership denials (#548)."""

import json

import pytest
from tests.support.paired import build_paired_control_harness

from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
    run_agent_loop,
)
from workgate_chat.hosted_chat.control_host.native_creation import create_native
from workgate_chat.hosted_chat.control_host.native_dispatch import (
    NativeToolDispatcher,
)
from workgate_chat.hosted_chat.control_host.native_tool_node import (
    NativeLoopToolNode,
)
from workgate_chat.hosted_chat.error_diagnostics import generation_failure
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.graph.loop_checkpoint import OwnedLoopCheckpoint
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelToolCall,
    ProviderConfig,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
    NativeTaskOwnershipError,
    NativeTaskPreDispatchDenied,
)
from workgate_core.config.settings import clear_settings_cache, get_settings
from workgate_protocol.protocol.ids import (
    new_reserved_job_id,
    new_reserved_shell_id,
    new_task_id,
)

SCOPES = {"shell:read", "shell:write", "shell:execute"}


@pytest.fixture
def bound(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("WORKGATE_AGENT_BRIDGE_ENABLED", "false")
    monkeypatch.setenv("WORKGATE_AUTH_MODE", "none")
    clear_settings_cache()
    (tmp_path / "project").mkdir()
    harness = build_paired_control_harness(get_settings())
    database = SQLiteDatabase(harness.control.config.state_dir)
    generation, _ = GenerationStore(database).begin(
        "local-user", {"text": "native denial recovery"}
    )
    lease = ActorLease.claim(database, "local-user", generation.run_id)
    assert lease is not None
    yield harness, DurableTaskRepository(database), lease, generation
    clear_settings_cache()


async def _owned_session(harness, repo, lease) -> str:
    task = await create_native(
        harness.control,
        repo,
        lease,
        ModelToolCall("t1", "task", {"action": "create", "label": "owned"}),
        machine=harness.executor_id,
        scopes=SCOPES,
        expires=None,
    )
    session = await create_native(
        harness.control,
        repo,
        lease,
        ModelToolCall(
            "s1",
            "session_start",
            {
                "executor_id": harness.executor_id,
                "task_id": task["task_id"],
                "workdir": "project",
            },
        ),
        machine=harness.executor_id,
        scopes=SCOPES,
        expires=None,
    )
    return session["session_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "build_args"),
    [
        (
            "job",
            lambda sid: {"session_id": sid, "cancel": [new_reserved_job_id()]},
        ),
        (
            "job",
            lambda sid: {"session_id": sid, "retry": [new_reserved_job_id()]},
        ),
        (
            "job",
            lambda sid: {"session_id": sid, "poll": [new_reserved_job_id()]},
        ),
        (
            "kill_persistent_shell",
            lambda sid: {
                "session_id": sid,
                "shell_id": new_reserved_shell_id(),
            },
        ),
        (
            "send_persistent_shell_input",
            lambda sid: {
                "session_id": sid,
                "shell_id": new_reserved_shell_id(),
                "input_text": "echo hi",
            },
        ),
        (
            "read_persistent_shell_output",
            lambda sid: {
                "session_id": sid,
                "shell_id": new_reserved_shell_id(),
            },
        ),
        (
            "resize_persistent_shell",
            lambda sid: {
                "session_id": sid,
                "shell_id": new_reserved_shell_id(),
                "cols": 80,
                "rows": 24,
            },
        ),
        ("task", lambda _sid: {"action": "get", "task_id": new_task_id()}),
    ],
)
async def test_untracked_native_task_denial_is_recoverable_before_dispatch(
    bound, monkeypatch, name, build_args
):
    harness, repo, lease, _ = bound
    sid = await _owned_session(harness, repo, lease)
    dispatcher = NativeToolDispatcher(harness.control)

    async def unexpected_transport(*args, **kwargs):
        pytest.fail("Rejected native task must not be dispatched to executor")

    monkeypatch.setattr(
        harness.control.executor_transport, "call", unexpected_transport
    )
    with pytest.raises(
        NativeTaskPreDispatchDenied, match="No operation was dispatched"
    ):
        await dispatcher.dispatch_model_call(
            repo,
            lease,
            ModelToolCall("stale-call", name, build_args(sid)),
            allowed_tools={name},
            scopes=SCOPES,
            expires=None,
            task_machine=harness.executor_id,
        )


@pytest.mark.asyncio
async def test_native_task_denial_returns_tool_result_and_generation_continues(
    bound, monkeypatch
):
    harness, repo, lease, _ = bound
    sid = await _owned_session(harness, repo, lease)
    checkpoint = OwnedLoopCheckpoint(lease)
    node = NativeLoopToolNode(
        harness.control,
        repo,
        checkpoint,
        allowed_tools={"job", "kill_persistent_shell"},
        scopes=SCOPES,
        expires=None,
        task_machine=harness.executor_id,
        check_grant=lambda: None,
    )
    state = AgentLoopState(
        AgentContext(
            ProviderConfig("openai", "m", "https://example.invalid", "fake"), []
        ),
        [{"role": "user", "content": "Stop the stale job"}],
    )
    await node.refresh_tools(state)

    async def unexpected_transport(*args, **kwargs):
        pytest.fail("Unknown native task was dispatched")

    monkeypatch.setattr(
        harness.control.executor_transport, "call", unexpected_transport
    )

    seen_turns: list[list[dict]] = []

    async def stream_tools(_profile, messages, **_kwargs):
        seen_turns.append(list(messages))
        if not any(m.get("role") == "tool" for m in messages):
            yield ModelToolCall(
                "stale-job",
                "job",
                {"session_id": sid, "cancel": [new_reserved_job_id()]},
            )
        else:
            assert messages[-1]["tool_call_id"] == "stale-job"
            assert "No operation was dispatched" in messages[-1]["content"]
            yield "Task unavailable; continuing."

    async def stream_text(_profile, _messages, **_kwargs):
        yield "unreachable"

    async def on_text(_chunk: str) -> None:
        return None

    messages = await run_agent_loop(
        state,
        stream_tools=stream_tools,
        stream_text=stream_text,
        dispatch=node.dispatch,
        on_text=on_text,
        save_state=checkpoint.save,
        preflight_calls=node.preflight,
    )
    assert len(seen_turns) == 2
    assert messages[-1]["content"] == "Task unavailable; continuing."


@pytest.mark.asyncio
async def test_live_native_task_ownership_loss_stays_fatal(bound, monkeypatch):
    harness, repo, lease, _ = bound
    sid = await _owned_session(harness, repo, lease)
    started = await create_native(
        harness.control,
        repo,
        lease,
        ModelToolCall(
            "sh1",
            "bash",
            {"session_id": sid, "command": "cat", "pty": True},
        ),
        machine=harness.executor_id,
        scopes=SCOPES,
        expires=None,
    )
    shell_id = started["result"]["shell_id"]

    checkpoint = OwnedLoopCheckpoint(lease)
    node = NativeLoopToolNode(
        harness.control,
        repo,
        checkpoint,
        allowed_tools={"read_persistent_shell_output"},
        scopes=SCOPES,
        expires=None,
        task_machine=harness.executor_id,
        check_grant=lambda: None,
    )
    state = AgentLoopState(
        AgentContext(
            ProviderConfig("openai", "m", "https://example.invalid", "fake"), []
        ),
        [],
    )
    await node.refresh_tools(state)

    original_call_tool = node.native._session._mcp.call_tool

    async def revoke_during_dispatch(tool_name, arguments):
        with repo.database.connect() as db:
            db.execute(
                "UPDATE agent_durable_tasks SET state='cancel_pending' "
                "WHERE kind='shell' AND native_id=?",
                (shell_id,),
            )
        return await original_call_tool(tool_name, arguments)

    monkeypatch.setattr(
        node.native._session._mcp, "call_tool", revoke_during_dispatch
    )
    call = ModelToolCall(
        "read-sh",
        "read_persistent_shell_output",
        {"session_id": sid, "shell_id": shell_id},
    )
    state.pending_calls = [call]
    state.tool_step_started = True
    await checkpoint.save(state, [call])
    with pytest.raises(
        NativeTaskOwnershipError, match="does not belong"
    ) as exc_info:
        await node.dispatch([call], state)
    assert not isinstance(exc_info.value, NativeTaskPreDispatchDenied)
    payload = json.loads(generation_failure(exc_info.value, lease.run_id))
    assert (
        payload["message"]
        == "NativeTaskOwnershipError: Native Shell does not belong to this conversation"
    )
