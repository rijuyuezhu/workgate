import pytest
from tests.hosted_chat.test_content_filters import _policy

from workgate_chat.hosted_chat.agents.agent_validation import clean_agent_config
from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.skills.skill_selection import (
    managed_model_skills,
    skill_selected,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


@pytest.fixture
def state(tmp_path):
    database = SQLiteDatabase(tmp_path)
    repo = ManagedSkills(database)
    first = repo.create(
        "alice", {"name": "first", "description": "first", "body": "secret"}
    )
    second = repo.create(
        "alice", {"name": "second", "description": "second", "body": "safe"}
    )
    foreign = repo.create(
        "bob", {"name": "first", "description": "first", "body": "foreign"}
    )
    return database, repo, first["_id"], second["_id"], foreign["_id"]


@pytest.mark.parametrize(
    "patch",
    [
        {"skills_enabled": 1},
        {"skills_scope": "other"},
        {"skills": "a"},
        {"skills": [""]},
        {"skills": [1]},
        {"skills": ["a"] * 257},
    ],
)
def test_invalid_selection(patch):
    with pytest.raises(ValueError):
        clean_agent_config(patch)


def test_owner_checked_revision(state):
    database, repo, first, second, foreign = state
    agents = AgentRepository(database)

    def create(**values):
        return agents.create(
            "alice", {"provider": "openai", "model": None, **values}
        )

    with pytest.raises(ValueError):
        create(skills=[foreign])
    with pytest.raises(ValueError):
        create(skills=["deployment:../bad"])
    agent = create(
        skills_enabled=True,
        skills_scope="selected",
        skills=[first, first, "deployment:review"],
    )
    assert agent["skills"] == [first, "deployment:review"]
    with pytest.raises(ValueError):
        agents.update("alice", agent["id"], {"skills": [foreign]})
    assert agents.get("alice", agent["id"]) == agent
    repo.delete("alice", first)
    with database.read_snapshot() as db:
        assert managed_model_skills(db, "alice", agent) == []


def test_scope_and_live_state(state):
    database, repo, first, second, foreign = state

    def visible(agent):
        with database.read_snapshot() as db:
            return {s["_id"] for s in managed_model_skills(db, "alice", agent)}

    assert visible(None) == {first, second}
    assert visible({}) == set()
    assert visible({"skills_enabled": True}) == {first, second}
    assert visible({"skills_enabled": True, "skills": [first]}) == {first}
    assert visible({"skills_enabled": True, "skills_scope": "none"}) == set()
    assert (
        visible(
            {"skills_enabled": True, "skills_scope": "selected", "skills": []}
        )
        == set()
    )
    assert visible(
        {"skills_enabled": True, "skills_scope": "all", "skills": [foreign]}
    ) == {first, second}
    repo.update_states("alice", {first: False})
    assert visible(None) == {second}
    repo.update(
        "alice",
        second,
        {
            "expectedVersion": 1,
            "frontmatter": {"disable-model-invocation": True},
        },
    )
    assert visible(None) == set()
    assert skill_selected(None, "deployment:review", {})
    assert not skill_selected(
        None, "deployment:review", {"deployment:review": False}
    )


def test_live_policy_change(state):
    database, repo, first, second, _ = state
    repo.update(
        "alice", first, {"expectedVersion": 1, "body": "Bearer secret-token"}
    )
    WorkspaceRepository(database).save_setting(
        "alice", "webui.filters.config", _policy("skills")
    )
    with database.read_snapshot() as db:
        assert [s["_id"] for s in managed_model_skills(db, "alice", None)] == [
            second
        ]
