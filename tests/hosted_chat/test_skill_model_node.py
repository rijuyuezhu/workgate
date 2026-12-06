"""Managed Skill tools are projected under live actor and owner authority."""

import json

import pytest
from tests.hosted_chat.test_content_filters import _policy
from tests.support.hosted_chat_http import runtime_for

from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
    AgentSuspended,
)
from workgate_chat.hosted_chat.approvals.approval_claims import (
    ApprovalClaimStore,
)
from workgate_chat.hosted_chat.content_filters import ContentFilterBlocked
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
from workgate_chat.hosted_chat.skills.managed_skill_files import (
    ManagedSkillFiles,
)
from workgate_chat.hosted_chat.skills.managed_skill_runtime import (
    SKILL_TOOLS,
    validate_skill_call,
)
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)

OWNER = "local-user"


@pytest.mark.parametrize(
    "name,args",
    [
        ("unknown", {"name": "managed/id"}),
        ("skill_load", {"name": "bad/name"}),
        ("skill_load", {"name": 1}),
        ("skill_load", {"name": "managed/id", "path": "extra"}),
        ("skill_read", {"name": "managed/id"}),
        ("skill_read", {"name": "managed/id", "path": "../secret"}),
    ],
)
def test_invalid_call(name, args):
    with pytest.raises(ValueError):
        validate_skill_call(ModelToolCall("test", name, args))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "load",
        "read",
        "no_grant",
        "no_capability",
        "disabled",
        "policy",
        "updated",
        "approval",
    ],
)
async def test_skill_node(tmp_path, mode):
    runtime = runtime_for(tmp_path)
    db = SQLiteDatabase(runtime.config.state_dir)
    skills = ManagedSkills(db)
    sid = skills.create(
        OWNER,
        {
            "name": "review",
            "description": "Review changes",
            "body": "read instructions",
            "alwaysApply": True,
        },
    )["_id"]
    ManagedSkillFiles(db).put_file(
        OWNER, sid, "note.txt", b"Bearer secret-token", expected_version=1
    )
    foreign = skills.create(
        "other",
        {"name": "review", "description": "Foreign", "body": "never disclose"},
    )["_id"]
    workspace = WorkspaceRepository(db)
    if mode == "approval":
        workspace.save_setting(OWNER, "approval.mode", "all")
    generation, _ = GenerationStore(db).begin(
        OWNER,
        {"text": "review", "model": "m"},
        native_admission={"scopes": ["shell:read"], "task_machine": None},
    )
    lease = ActorLease.claim(db, OWNER, generation.run_id)
    assert lease is not None
    context = AgentContext(
        ProviderConfig("openai", "m", "https://model.invalid", "fake"), []
    )

    def node(actor):
        return NativeLoopToolNode(
            runtime,
            DurableTaskRepository(db),
            OwnedLoopCheckpoint(actor),
            allowed_tools=set() if mode == "no_capability" else SKILL_TOOLS,
            scopes=set() if mode == "no_grant" else {"shell:read"},
            expires=None,
            task_machine=None,
            check_grant=lambda: None,
        )

    current = node(lease)
    state = AgentLoopState(context, [{"role": "user", "content": "review"}])
    call = ModelToolCall(
        "skill",
        "skill_read" if mode in {"read", "policy"} else "skill_load",
        {
            "name": "managed/" + sid,
            **({"path": "note.txt"} if mode in {"read", "policy"} else {}),
        },
    )
    await current.refresh_tools(state)
    projected = current.project_messages(state)
    if mode in {"no_grant", "no_capability"}:
        assert not state.context.tools
        assert sid not in str(projected)
        assert "read instructions" not in str(projected)
        assert projected[-1] == state.messages[-1]
        with pytest.raises(PermissionError):
            current.preflight([call], state)
        return
    assert {
        tool["function"]["name"] for tool in state.context.tools
    } == SKILL_TOOLS
    assert sid in projected[0]["content"]
    assert "read instructions" in projected[0]["content"]
    assert foreign not in str(projected)
    assert (
        current.project_messages(state, include_resources=False)
        == state.messages
    )
    with pytest.raises(PermissionError):
        current.preflight(
            [
                ModelToolCall(
                    "bad", "skill_load", {"name": "managed/" + foreign}
                )
            ],
            state,
        )
    current.preflight([call], state)
    state.step = state.model_turn = 1
    state.pending_calls = [call]
    state.tool_step_started = True
    await current.checkpoint.save(state, [call])
    if mode == "approval":
        with pytest.raises(AgentSuspended):
            await current.dispatch([call], state)
        approvals = ApprovalClaimStore(db)
        pending = approvals.pending(OWNER, generation.run_id)
        assert pending is not None
        approvals.claim(
            OWNER,
            generation.run_id,
            pending["actionId"],
            [{"tool_call_id": call.call_id, "decision": "approve"}],
        )
        resumed = ActorLease.claim(db, OWNER, generation.run_id)
        assert resumed is not None
        current = node(resumed)
        restored = current.checkpoint.restore(context)
        assert restored is not None
        state = restored.state
    result = await current.dispatch([call], state)
    content = json.loads(result.messages[0]["content"])
    assert content["content"] == (
        "Bearer secret-token"
        if mode in {"read", "policy"}
        else "read instructions"
    )
    assert (await current.dispatch([call], state)).messages == result.messages
    if mode == "disabled":
        skills.update_states(OWNER, {sid: False})
        assert "read instructions" not in str(current.project_messages(state))
        with pytest.raises(PermissionError):
            await current.dispatch([call], state)
    if mode == "updated":
        skills.update(OWNER, sid, {"expectedVersion": 2, "body": "changed"})
        with pytest.raises(PermissionError, match="receipt changed"):
            await current.dispatch([call], state)
    if mode == "policy":
        workspace.save_setting(OWNER, "webui.filters.config", _policy("skills"))
        with pytest.raises(ContentFilterBlocked):
            await current.dispatch([call], state)
        history = [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": call.call_id, "function": {"name": call.name}}
                ],
            },
            *result.messages,
        ]
        with pytest.raises(ContentFilterBlocked):
            current.validate_model_input(state, history)
        history[-1] = {
            **history[-1],
            "content": '{"content":"Bearer secret-token"',
        }
        with pytest.raises(ContentFilterBlocked):
            current.validate_model_input(state, history)
