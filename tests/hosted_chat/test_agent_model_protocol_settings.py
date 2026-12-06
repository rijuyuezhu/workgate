"""Tests for agent model protocol config normalization (#441)."""

from pathlib import Path

from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase


def test_agent_normalizes_legacy_model_parameters_and_web_search(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    repo = AgentRepository(db)

    created = repo.create(
        "alice",
        {
            "name": "Protocol Agent",
            "provider": "openai",
            "model": "gpt-5",
            "model_parameters": {
                "temperature": 0.4,
                "web_search": False,
                "useResponsesApi": True,
                "url_context": True,
                "resendFiles": False,
                "imageDetail": "high",
                "fileTokenLimit": 4096,
                "disableStreaming": True,
                "region": "us-east-1",
            },
        },
    )
    assert created["web_search"] is False
    assert created["model_parameters"] == {"temperature": 0.4}

    fetched = repo.get("alice", created["id"])
    assert fetched is not None
    assert fetched["web_search"] is False
    assert fetched["model_parameters"] == {"temperature": 0.4}

    updated = repo.update(
        "alice",
        created["id"],
        {
            "model_parameters": {
                "temperature": 0.2,
                "useResponsesApi": False,
                "region": "eu-west-1",
            }
        },
    )
    assert updated is not None
    assert updated["model_parameters"] == {"temperature": 0.2}

    versions = repo.versions("alice", created["id"])
    assert versions is not None
    assert all("useResponsesApi" not in v["model_parameters"] for v in versions)


def test_agent_defaults_web_search_true_when_absent(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    repo = AgentRepository(db)
    created = repo.create(
        "alice",
        {
            "name": "Default Search Agent",
            "provider": "openai",
            "model": "gpt-5",
        },
    )
    assert created["web_search"] is True
