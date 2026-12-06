"""Tests for completed generation event stream retention and terminal hydration."""

import asyncio
import json
from pathlib import Path

import pytest

from workgate_chat.hosted_chat.generations.generation_event_retention import (
    RETENTION_SECONDS,
    compact_generation_events,
    serve_generation_event_retention,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import DB_NAME, SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import _json, _now


def _seed_terminal_run(
    database: SQLiteDatabase,
    *,
    owner: str = "alice",
    conversation_id: str = "conv-1",
    run_id: str = "run-1",
    updated_at: int,
    with_pending_delivery: bool = False,
) -> None:
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO conversations(id,owner,title,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (conversation_id, owner, "chat", updated_at, updated_at),
        )
        db.execute(
            "INSERT INTO messages(id,conversation_id,parent_id,role,text,content,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                f"msg-req-{run_id}",
                conversation_id,
                None,
                "user",
                "hello",
                "[]",
                updated_at,
                updated_at,
            ),
        )
        db.execute(
            "INSERT INTO messages(id,conversation_id,parent_id,role,text,content,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                f"msg-resp-{run_id}",
                conversation_id,
                f"msg-req-{run_id}",
                "assistant",
                "world",
                _json([{"type": "text", "text": "world"}]),
                updated_at,
                updated_at,
            ),
        )
        db.execute(
            "INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at,events_compacted) "
            "VALUES(?,?,?,?,?,?,0)",
            (
                run_id,
                conversation_id,
                "complete",
                _json({"responseMessageId": f"msg-resp-{run_id}"}),
                updated_at,
                updated_at,
            ),
        )
        db.execute(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            (
                run_id,
                _json({"event": "on_message_delta", "data": {"text": "w"}}),
            ),
        )
        db.execute(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            (
                run_id,
                _json(
                    {
                        "event": "attachment",
                        "data": {
                            "type": "memory",
                            "key": "pref",
                            "value": "dark",
                        },
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            (
                run_id,
                _json(
                    {
                        "final": True,
                        "requestMessage": {
                            "messageId": f"msg-req-{run_id}",
                            "text": "hello",
                        },
                        "responseMessage": {
                            "messageId": f"msg-resp-{run_id}",
                            "text": "world",
                        },
                    }
                ),
            ),
        )
        if with_pending_delivery:
            db.execute(
                "INSERT INTO agent_event_source_keys("
                "id,owner,label,token_hash,permissions,created_at"
                ") VALUES(?,?,?,?,?,?)",
                (
                    f"key-{run_id}",
                    owner,
                    "hook",
                    f"hash-{run_id}",
                    "{}",
                    updated_at,
                ),
            )
            db.execute(
                "INSERT INTO agent_event_deliveries("
                "id,owner,source_key_id,fingerprint,envelope,mode,ordering_key,"
                "status,run_id,available_at,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"deliv-{run_id}",
                    owner,
                    f"key-{run_id}",
                    f"fp-{run_id}",
                    "{}",
                    "fire",
                    "lane-1",
                    "pending",
                    run_id,
                    updated_at,
                    updated_at,
                    updated_at,
                ),
            )


def test_compact_generation_events_preserves_memory_and_hydrates_messages(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    now = _now()
    old = now - (RETENTION_SECONDS + 120) * 1_000_000
    _seed_terminal_run(database, run_id="run-old", updated_at=old)
    _seed_terminal_run(
        database,
        conversation_id="conv-recent",
        run_id="run-recent",
        updated_at=now - 60 * 1_000_000,
    )
    _seed_terminal_run(
        database,
        conversation_id="conv-fenced",
        run_id="run-fenced",
        updated_at=old,
        with_pending_delivery=True,
    )

    assert compact_generation_events(database, now=now) == 1
    assert compact_generation_events(database, now=now) == 0

    with database.connect() as db:
        rows = db.execute(
            "SELECT data FROM generation_events WHERE run_id='run-old' ORDER BY seq"
        ).fetchall()
        assert len(rows) == 2
        mem_event = json.loads(rows[0]["data"])
        final_raw = json.loads(rows[1]["data"])
        assert mem_event["event"] == "attachment"
        assert final_raw["requestMessage"] == {"messageId": "msg-req-run-old"}
        assert final_raw["responseMessage"] == {"messageId": "msg-resp-run-old"}

    store = GenerationStore(database)
    hydrated = store.events("alice", "run-old")
    assert len(hydrated) == 2
    final_hydrated = hydrated[1][1]
    assert final_hydrated["requestMessage"]["text"] == "hello"
    assert final_hydrated["responseMessage"]["text"] == "world"

    with database.connect() as db:
        db.execute("DELETE FROM messages WHERE id='msg-resp-run-old'")
    hydrated_after_delete = store.events("alice", "run-old")
    assert "responseMessage" not in hydrated_after_delete[1][1]
    assert hydrated_after_delete[1][1]["requestMessage"]["text"] == "hello"


@pytest.mark.asyncio
async def test_serve_generation_event_retention_skips_unused_db_and_drains(
    tmp_path: Path,
) -> None:
    unused = tmp_path / "unused"
    unused.mkdir()
    task = asyncio.create_task(serve_generation_event_retention(unused))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (unused / "hosted-chat" / DB_NAME).exists()

    used = tmp_path / "used"
    database = SQLiteDatabase(used)
    old = _now() - (RETENTION_SECONDS + 120) * 1_000_000
    _seed_terminal_run(database, run_id="run-bg", updated_at=old)
    bg_task = asyncio.create_task(serve_generation_event_retention(used))
    await asyncio.sleep(0.15)
    bg_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bg_task
    with database.connect() as db:
        compacted = db.execute(
            "SELECT events_compacted FROM runs WHERE id='run-bg'"
        ).fetchone()[0]
    assert compacted == 1


def test_retention_keeps_active_waiting_and_incomplete_legacy_runs(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    now = _now()
    old = now - (RETENTION_SECONDS + 300) * 1_000_000
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO conversations(id,owner,title,created_at,updated_at) "
            "VALUES('conv-keep','alice','chat',?,?)",
            (old, old),
        )
        for run_id, status, with_final in (
            ("run-running", "running", False),
            ("run-waiting", "requires_action", False),
            ("run-legacy-no-final", "complete", False),
        ):
            db.execute(
                "INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at,events_compacted) "
                "VALUES(?,?,?,?,?,?,0)",
                (run_id, "conv-keep", status, "{}", old, old),
            )
            db.execute(
                "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
                (
                    run_id,
                    _json({"event": "on_message_delta", "data": {"text": "x"}}),
                ),
            )
            if with_final:
                db.execute(
                    "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
                    (run_id, _json({"final": True})),
                )

    assert compact_generation_events(database, now=now) == 0
    with database.connect() as db:
        for run_id in ("run-running", "run-waiting", "run-legacy-no-final"):
            row = db.execute(
                "SELECT events_compacted FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            assert row["events_compacted"] == 0


def test_pending_delivery_keeps_tool_evidence_until_settled(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    now = _now()
    old = now - (RETENTION_SECONDS + 300) * 1_000_000
    _seed_terminal_run(
        database,
        conversation_id="conv-deliv",
        run_id="run-deliv",
        updated_at=old,
        with_pending_delivery=True,
    )
    # While delivery is pending, compaction must not strip delta/tool evidence.
    assert compact_generation_events(database, now=now) == 0
    with database.connect() as db:
        before = db.execute(
            "SELECT count(*) FROM generation_events WHERE run_id='run-deliv'"
        ).fetchone()[0]
    assert before == 3

    # Once delivery settles, the terminal run compacts cleanly.
    with database.connect() as db:
        db.execute(
            "UPDATE agent_event_deliveries SET status='succeeded' WHERE run_id='run-deliv'"
        )
    assert compact_generation_events(database, now=now) == 1
    with database.connect() as db:
        after = db.execute(
            "SELECT count(*) FROM generation_events WHERE run_id='run-deliv'"
        ).fetchone()[0]
    assert after == 2


@pytest.mark.asyncio
async def test_retention_service_recovers_from_transient_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workgate_chat.hosted_chat.generations import (
        generation_event_retention as ret_mod,
    )

    database = SQLiteDatabase(tmp_path)
    old = _now() - (RETENTION_SECONDS + 300) * 1_000_000
    _seed_terminal_run(database, run_id="run-recover", updated_at=old)

    real_compact = ret_mod.compact_generation_events
    calls = 0
    recovered = asyncio.Event()

    def _flaky_compact(db: SQLiteDatabase, *args, **kwargs) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient sqlite failure")
        result = real_compact(db, *args, **kwargs)
        recovered.set()
        return result

    real_sleep = asyncio.sleep

    async def _fast_sleep(_seconds: float) -> None:
        await real_sleep(0.01)

    monkeypatch.setattr(ret_mod, "compact_generation_events", _flaky_compact)
    monkeypatch.setattr(ret_mod.asyncio, "sleep", _fast_sleep)

    task = asyncio.create_task(serve_generation_event_retention(tmp_path))
    try:
        await asyncio.wait_for(recovered.wait(), timeout=2.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert calls >= 2
    with database.connect() as db:
        compacted = db.execute(
            "SELECT events_compacted FROM runs WHERE id='run-recover'"
        ).fetchone()[0]
    assert compacted == 1
