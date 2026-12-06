"""Current-turn Skill selection, distinct from model-invocation visibility."""

import json

import pytest
from tests.hosted_chat.test_content_filters import _policy
from tests.hosted_chat.test_installed_skill_runtime import state as state

from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
)
from workgate_chat.hosted_chat.control_host.installed_skills import (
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
from workgate_chat.hosted_chat.providers.provider_common import ProviderConfig
from workgate_chat.hosted_chat.skills.managed_skill_runtime import SKILL_TOOLS
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.skills.manual_skills import (
    manual_context,
    manual_skill_ids,
)
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)

OWNER = "local-user"
ADMISSION = {"scopes": ["shell:read"], "task_machine": None}


@pytest.mark.parametrize(
    "value", ["x", {}, [1], [""], ["x" * 257], ["x"] * 17, ["x", "x"]]
)
def test_invalid_manual_ids(value):
    with pytest.raises(ValueError):
        manual_skill_ids(value)


def test_manual_selection_and_admission(state):
    runtime, database, _ = state
    skills = ManagedSkills(database)

    def create(name, **kwargs):
        return skills.create(
            OWNER,
            {
                "name": name,
                "description": name,
                "body": kwargs.pop("body", name),
                **kwargs,
            },
        )["_id"]

    sid = create("manual", frontmatter={"disable-model-invocation": True})
    hidden = create("private", frontmatter={"user-invocable": False})
    foreign = skills.create(
        "other", {"name": "foreign", "description": "foreign", "body": "hidden"}
    )["_id"]
    ids = [sid, "deployment:review"]

    def installed(db, owner, agent, name):
        return installed_result(runtime, db, owner, (agent,), name)

    store = GenerationStore(database, installed_skill=installed)
    with database.read_snapshot() as db:
        assert manual_skill_ids(None) == []
        assert manual_context(db, OWNER, None, []) == ""
        text = manual_context(db, OWNER, None, ids, installed=installed)
        assert "## manual" in text and "native review" in text
        with pytest.raises(PermissionError):
            manual_context(db, OWNER, None, ["deployment:review"])
        for denied in (hidden, foreign, "missing"):
            with pytest.raises(PermissionError):
                manual_context(db, OWNER, None, [denied])
        with pytest.raises(PermissionError):
            manual_context(
                db, OWNER, {"skills_enabled": False}, ids, installed=installed
            )
    payload = {
        "text": "review",
        "model": "m",
        "manualSkills": ids,
        "clientRequestId": "turn",
    }
    with pytest.raises(PermissionError):
        store.begin(OWNER, payload)
    generation, fresh = store.begin(OWNER, payload, native_admission=ADMISSION)
    assert fresh
    assert store.begin(OWNER, payload, native_admission=ADMISSION) == (
        generation,
        False,
    )
    with pytest.raises(ValueError, match="different manual Skills"):
        store.begin(
            OWNER, {**payload, "manualSkills": []}, native_admission=ADMISSION
        )
    assert (
        WorkspaceRepository(database).messages(
            OWNER, generation.conversation_id
        )["messages"][0]["manualSkills"]
        == ids
    )
    with database.read_snapshot() as db:
        run = json.loads(
            db.execute(
                "SELECT state FROM runs WHERE id=?", (generation.run_id,)
            ).fetchone()[0]
        )
        assert run["manualSkills"] == ids

    lease = ActorLease.claim(database, OWNER, generation.run_id)
    assert lease is not None
    node = NativeLoopToolNode(
        runtime,
        DurableTaskRepository(database),
        OwnedLoopCheckpoint(lease),
        allowed_tools=SKILL_TOOLS,
        scopes={"shell:read"},
        expires=None,
        task_machine=None,
        check_grant=lambda: None,
    )
    model_state = AgentLoopState(
        AgentContext(
            ProviderConfig("openai", "m", "https://model.invalid", "fake"), []
        ),
        [{"role": "user", "content": "review"}],
    )
    projected = node.project_messages(model_state)
    assert "Manually selected Skills" in projected[0]["content"]
    assert "## manual" in projected[0]["content"]
    assert "managed/" + sid not in str(projected)
    assert (
        node.project_messages(model_state, include_resources=False)
        == model_state.messages
    )
    skills.update_states(OWNER, {sid: False})
    with pytest.raises(PermissionError):
        node.project_messages(model_state)
    assert store.finish(
        OWNER, generation.run_id, status="complete", actor_lease=lease
    )
    followup, _ = store.begin(
        OWNER,
        {
            "conversationId": generation.conversation_id,
            "text": "next",
            "model": "m",
        },
        native_admission=ADMISSION,
    )
    lease2 = ActorLease.claim(database, OWNER, followup.run_id)
    assert lease2 is not None
    node2 = NativeLoopToolNode(
        runtime,
        DurableTaskRepository(database),
        OwnedLoopCheckpoint(lease2),
        allowed_tools=SKILL_TOOLS,
        scopes={"shell:read"},
        expires=None,
        task_machine=None,
        check_grant=lambda: None,
    )
    assert "Manually selected Skills" not in str(
        node2.project_messages(model_state)
    )


def test_manual_budget_and_policy(state):
    runtime, database, _ = state
    skills = ManagedSkills(database)
    ids = [
        skills.create(
            OWNER,
            {"name": f"large-{i}", "description": "large", "body": "界" * 7000},
        )["_id"]
        for i in range(5)
    ]
    with database.read_snapshot() as db:
        text = manual_context(db, OWNER, None, ids)
        assert len(text.encode()) <= 64000
        assert "## large-0" in text
        assert "## large-4" not in text
        with pytest.raises(PermissionError):
            manual_context(db, OWNER, None, ids + ["missing"])
    blocked = skills.create(
        OWNER,
        {
            "name": "blocked",
            "description": "blocked",
            "body": "Bearer secret-token",
        },
    )["_id"]
    WorkspaceRepository(database).save_setting(
        OWNER, "webui.filters.config", _policy("skills")
    )
    with database.read_snapshot() as db, pytest.raises(PermissionError):
        # All explicit IDs must remain available, regardless of context budget.
        manual_context(db, OWNER, None, ids + [blocked])


def test_http_manual_skills_reach_provider_only(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.support.hosted_chat_http import provider, runtime_for

    from workgate_chat.hosted_chat import http as hosted_chat
    from workgate_control.control.http.app import build_http_app

    runtime = runtime_for(tmp_path)
    database = provider(runtime)
    sid = ManagedSkills(database).create(
        OWNER,
        {
            "name": "manual",
            "description": "Manual",
            "body": "private selected instruction",
            "frontmatter": {"disable-model-invocation": True},
        },
    )["_id"]
    seen = []
    original = hosted_chat.run_authenticated_generation

    async def stream(profile, messages, **kwargs):
        seen.append(messages)
        yield "done"

    async def execute(*args, **kwargs):
        return await original(
            *args, **kwargs, stream_tools=stream, stream_text=stream
        )

    monkeypatch.setattr(hosted_chat, "run_authenticated_generation", execute)
    prefix = "/api/ui/chat/generations"
    with TestClient(build_http_app(runtime=runtime)) as client:
        response = client.post(
            prefix,
            json={
                "text": "test",
                "provider": "test-provider",
                "model": "test-model",
                "manualSkills": [sid],
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["runId"]
        events = client.get(prefix + "/" + run_id + "/events")
        assert events.status_code == 200
        assert "private selected instruction" not in events.text
    assert any(
        "private selected instruction" in str(messages) for messages in seen
    )
    generation = GenerationStore(database).get(OWNER, run_id)
    assert generation is not None and generation.status == "complete"
    assert "private selected instruction" not in str(
        WorkspaceRepository(database).messages(
            OWNER, generation.conversation_id
        )
    )
