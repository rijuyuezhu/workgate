"""Tests for completed generation event stream retention and terminal hydration."""

import asyncio
import json
from pathlib import Path

import pytest

from workgate.hosted_chat.database import DB_NAME, SQLiteDatabase
from workgate.hosted_chat.generation_event_retention import (
    RETENTION_SECONDS,
    compact_generation_events,
    serve_generation_event_retention,
)
from workgate.hosted_chat.generations import GenerationStore
from workgate.hosted_chat.storage import _json, _now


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
