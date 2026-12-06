"""Tests for continuous schedule consecutive failure limits (#552)."""

from pathlib import Path

import pytest

from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.schedules.schedule_occurrences import (
    ScheduleOccurrences,
    _settle,
)
from workgate_chat.hosted_chat.schedules.schedules import ScheduleRepository
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase


def test_continuous_schedule_disables_after_consecutive_failure_limit_and_resets_on_reenable(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    agent = AgentRepository(database).create(
        "alice",
        {
            "name": "Monitor",
            "provider": "openai",
            "model": "gpt-4o",
            "instructions": "check",
        },
    )
    repo = ScheduleRepository(database)
    occurrences = ScheduleOccurrences(database)

    with pytest.raises(ValueError, match="failure limit"):
        repo.create(
            "alice",
            {
                "clientRequestId": "req-invalid",
                "name": "bad",
                "prompt": "ping",
                "agent_id": agent["id"],
                "cadence": {
                    "frequency": "continuous",
                    "delayMinutes": 0,
                    "maxConsecutiveFailures": -1,
                },
                "timezone": "UTC",
            },
        )

    created = repo.create(
        "alice",
        {
            "clientRequestId": "req-1",
            "name": "watcher",
            "prompt": "check",
            "agent_id": agent["id"],
            "cadence": {
                "frequency": "continuous",
                "delayMinutes": 0,
                "maxConsecutiveFailures": 2,
            },
            "timezone": "UTC",
        },
    )
    sid = created["id"]
    assert created["consecutiveFailureCount"] == 0
    assert "disabledReason" not in created

    claimed = occurrences.claim_due(owner="alice", schedule_id=sid, manual=True)
    assert len(claimed) == 1
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM webui_schedule_runs WHERE id=?", (claimed[0].id,)
        ).fetchone()
        _settle(db, row, "error", "boom-1")
    after_one = repo.get("alice", sid)
    assert after_one["enabled"] is True
    assert after_one["consecutiveFailureCount"] == 1
    assert "disabledReason" not in after_one

    with database.connect() as db:
        db.execute("UPDATE webui_schedules SET next_run=0 WHERE id=?", (sid,))
    claimed2 = occurrences.claim_due(owner="alice", schedule_id=sid)
    assert len(claimed2) == 1
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row2 = db.execute(
            "SELECT * FROM webui_schedule_runs WHERE id=?", (claimed2[0].id,)
        ).fetchone()
        _settle(db, row2, "error", "boom-2")
    after_two = repo.get("alice", sid)
    assert after_two["enabled"] is False
    assert after_two["consecutiveFailureCount"] == 2
    assert after_two["disabledReason"] == "too_many_failures"
    assert after_two["nextRunAt"] is None

    reenabled = repo.update("alice", sid, {"enabled": True})
    assert reenabled["enabled"] is True
    assert reenabled["consecutiveFailureCount"] == 0
    assert "disabledReason" not in reenabled
