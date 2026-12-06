"""Tests for continuous scheduled chat cadence (#442) and removed count quota (#446)."""

import pytest

from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.schedules.schedule_cadence import next_run
from workgate_chat.hosted_chat.schedules.schedule_occurrences import (
    ScheduleOccurrences,
    _settle,
)
from workgate_chat.hosted_chat.schedules.schedules import (
    SCHEDULE_LIMITS,
    ScheduleRepository,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase


def test_continuous_cadence_validation_and_next_run() -> None:
    assert "maxPerUser" not in SCHEDULE_LIMITS
    base = 1_700_000_000_000
    assert (
        next_run(
            {"frequency": "continuous", "delayMinutes": 0},
            "UTC",
            after_ms=base,
        )
        == base
    )
    assert (
        next_run(
            {"frequency": "continuous", "delayMinutes": 15},
            "UTC",
            after_ms=base,
        )
        == base + 15 * 60_000
    )
    with pytest.raises(ValueError, match="Invalid continuous schedule delay"):
        next_run(
            {"frequency": "continuous", "delayMinutes": -1},
            "UTC",
            after_ms=base,
        )
    with pytest.raises(ValueError, match="Invalid continuous cadence fields"):
        next_run(
            {"frequency": "continuous", "delayMinutes": 0, "extra": 1},
            "UTC",
            after_ms=base,
        )


def test_continuous_schedule_claim_and_failure_retry_floor(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = AgentRepository(db)
    agent = repo.create(
        "owner",
        {
            "name": "Continuous Agent",
            "provider": "openai",
            "model": "gpt-5",
            "instructions": "Run continuously",
        },
    )
    store = ScheduleRepository(db)
    created = store.create(
        "owner",
        {
            "name": "Continuous loop",
            "prompt": "Check status",
            "agent_id": agent["id"],
            "cadence": {"frequency": "continuous", "delayMinutes": 0},
            "timezone": "UTC",
            "clientRequestId": "cont-1",
        },
    )
    assert created["nextRunAt"] is not None

    occ = ScheduleOccurrences(db)
    claimed = occ.claim_due()
    assert len(claimed) == 1
    with db.read_snapshot() as conn:
        row = conn.execute(
            "SELECT next_run FROM webui_schedules WHERE id=?", (created["id"],)
        ).fetchone()
        assert row["next_run"] is None
        run_row = conn.execute(
            "SELECT * FROM webui_schedule_runs WHERE id=?", (claimed[0].id,)
        ).fetchone()

    with db.connect() as conn:
        _settle(conn, run_row, "error", error="boom")
        after = conn.execute(
            "SELECT next_run, updated_at FROM webui_schedules WHERE id=?",
            (created["id"],),
        ).fetchone()
    assert after["next_run"] >= after["updated_at"] // 1000 + 5 * 60_000
