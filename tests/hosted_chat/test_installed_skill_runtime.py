"""The chat model consumes the same Control Skill sources as Agent Bridge."""

import json
from dataclasses import replace

import pytest
from tests.agent.test_control_wide_skills import install
from tests.hosted_chat.test_content_filters import _policy
from tests.support.hosted_chat_http import runtime_for

from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
)
from workgate_chat.hosted_chat.content_filters import ContentFilterBlocked
from workgate_chat.hosted_chat.control_host.installed_skills import (
    installed_catalog,
    installed_result,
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
from workgate_chat.hosted_chat.skills.managed_skill_runtime import (
    SKILL_TOOLS,
    managed_catalog,
)
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)

OWNER = "local-user"


@pytest.fixture
def state(tmp_path):
    runtime = runtime_for(tmp_path)
    runtime.config = replace(
        runtime.config,
        agent_bridge_enabled=True,
        agent_config_dir=tmp_path / "agent",
    )
    runtime.agent_bridge._settings = runtime.config
    root = runtime.config.agent_config_dir / "skills"
    install(root, "review", "native review")
    install(root, "other", "other native")
    (root / "review" / ".git").mkdir()
    (root / "review" / ".git" / "hidden").write_text(
        "never expose", encoding="utf-8"
    )
    return runtime, SQLiteDatabase(runtime.config.state_dir), root


def test_catalog_selection_and_native_read(state):
    runtime, database, root = state
    managed = ManagedSkills(database).create(
        OWNER, {"name": "review", "description": "Managed", "body": "managed"}
    )["_id"]
    with database.read_snapshot() as db:
        records = installed_catalog(runtime, db, OWNER, (None,))
        assert {record["name"] for record in records} == {"review", "other"}
        catalog = managed_catalog(db, OWNER, None, installed=records)
        assert (
            "managed/" + managed in catalog
            and "- review: native review" in catalog
        )
        result = installed_result(runtime, db, OWNER, (None,), "review")
        assert "native review" in result["content"]
        assert "source_path" not in result and str(root) not in str(result)
        result = installed_result(
            runtime, db, OWNER, (None,), "review", path="guide.md"
        )
        assert "Guide from native review" in result["content"]
        for path in ("../guide.md", "SKILL.md", ".git/hidden", "missing"):
            with pytest.raises(ValueError):
                installed_result(
                    runtime, db, OWNER, (None,), "review", path=path
                )
        with pytest.raises(PermissionError):
            installed_result(runtime, db, OWNER, (None,), "missing")
        parent = {
            "skills_enabled": True,
            "skills_scope": "selected",
            "skills": ["deployment:other"],
        }
        assert [
            r["name"]
            for r in installed_catalog(runtime, db, OWNER, (parent, None))
        ] == ["other"]
        with pytest.raises(PermissionError):
            installed_result(runtime, db, OWNER, (parent, None), "review")
    ManagedSkills(database).update_states(OWNER, {"deployment:review": False})
    with database.read_snapshot() as db:
        assert [
            r["name"] for r in installed_catalog(runtime, db, OWNER, (None,))
        ] == ["other"]
        assert {
            r["name"] for r in installed_catalog(runtime, db, "other", (None,))
        } == {"review", "other"}
    runtime.config = replace(runtime.config, agent_bridge_enabled=False)
    with database.read_snapshot() as db:
        assert installed_catalog(runtime, db, OWNER, (None,)) == ()
        with pytest.raises(PermissionError):
            installed_result(runtime, db, OWNER, (None,), "other")


def test_live_content_policy(state):
    runtime, database, root = state
    (root / "review" / "SKILL.md").write_text(
        "---\ndescription: review\n---\nBearer secret-token\n", encoding="utf-8"
    )
    (root / "other" / "guide.md").write_text(
        "Bearer secret-token", encoding="utf-8"
    )
    install(root, "hidden", "Bearer secret-token")
    WorkspaceRepository(database).save_setting(
        OWNER, "webui.filters.config", _policy("skills")
    )
    with database.read_snapshot() as db:
        assert {
            r["name"] for r in installed_catalog(runtime, db, OWNER, (None,))
        } == {"review", "other"}
        with pytest.raises(ContentFilterBlocked):
            installed_result(runtime, db, OWNER, (None,), "review")
        with pytest.raises(ContentFilterBlocked):
            installed_result(
                runtime, db, OWNER, (None,), "review", path="guide.md"
            )
        with pytest.raises(ContentFilterBlocked):
            installed_result(
                runtime, db, OWNER, (None,), "other", path="guide.md"
            )
        with pytest.raises(PermissionError):
            installed_result(runtime, db, OWNER, (None,), "hidden")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["skill_load", "skill_read"])
async def test_model_node_and_replay(state, tool):
    runtime, db, root = state
    generation, _ = GenerationStore(db).begin(
        OWNER,
        {"text": "review", "model": "m"},
        native_admission={"scopes": ["shell:read"], "task_machine": None},
    )
    lease = ActorLease.claim(db, OWNER, generation.run_id)
    assert lease is not None
    node = NativeLoopToolNode(
        runtime,
        DurableTaskRepository(db),
        OwnedLoopCheckpoint(lease),
        allowed_tools=SKILL_TOOLS,
        scopes={"shell:read"},
        expires=None,
        task_machine=None,
        check_grant=lambda: None,
    )
    context = AgentContext(
        ProviderConfig("openai", "m", "https://model.invalid", "fake"), []
    )
    state = AgentLoopState(context, [{"role": "user", "content": "review"}])
    await node.refresh_tools(state)
    assert {t["function"]["name"] for t in context.tools} == SKILL_TOOLS
    assert (
        "- review: native review" in node.project_messages(state)[0]["content"]
    )
    path = "guide.md" if tool == "skill_read" else "SKILL.md"
    call = ModelToolCall(
        "read",
        tool,
        {"name": "review", **({"path": path} if tool == "skill_read" else {})},
    )
    node.preflight([call], state)
    state.step = state.model_turn = 1
    state.pending_calls = [call]
    state.tool_step_started = True
    await node.checkpoint.save(state, [call])
    result = await node.dispatch([call], state)
    assert (
        "native review" in json.loads(result.messages[0]["content"])["content"]
    )
    assert (await node.dispatch([call], state)).messages == result.messages
    (root / "review" / path).write_text("Changed", encoding="utf-8")
    with pytest.raises(PermissionError, match="receipt changed"):
        await node.dispatch([call], state)
