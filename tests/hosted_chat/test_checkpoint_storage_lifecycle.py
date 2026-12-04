"""Tests for bounded checkpoint history, maintenance, and legacy SQLite compaction."""

import asyncio
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from workgate.hosted_chat.checkpoints import (
    RUNTIME_HISTORY,
    TERMINAL_GRACE_SECONDS,
    SQLiteCheckpointSaver,
    maintain_checkpoints,
    migrate_legacy_checkpoint_database,
    reclaim_free_pages,
    serve_checkpoint_maintenance,
)
from workgate.hosted_chat.database import DB_NAME, SQLiteDatabase


def _seed_run(
    database: SQLiteDatabase,
    *,
    owner: str = "owner-1",
    conversation_id: str = "conv-1",
    run_id: str = "run-1",
    status: str = "running",
    updated_at: int | None = None,
) -> None:
    ts = int(time.time()) if updated_at is None else updated_at
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO conversations(id,owner,title,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (conversation_id, owner, "test", ts, ts),
        )
        db.execute(
            "INSERT OR REPLACE INTO runs(id,conversation_id,status,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (run_id, conversation_id, status, "{}", ts, ts),
        )


def test_new_database_enables_incremental_auto_vacuum(tmp_path: Path) -> None:
    database = SQLiteDatabase(tmp_path)
    with database.connect() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2


def test_bounded_history_trims_old_checkpoints_and_rejects_stale_writes(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    with pytest.raises(ValueError, match="predecessor"):
        SQLiteCheckpointSaver(database, "owner-1", history_limit=1)

    saver = SQLiteCheckpointSaver(
        database, "owner-1", history_limit=RUNTIME_HISTORY
    )
    base = saver.config("conv-1", "ns-1", event_actor=True)
    parent = base
    for idx in range(1, 6):
        cid = f"cp-{idx:04d}"
        parent = saver.put(
            parent,
            {"id": cid, "channel_values": {"step": idx}},
            {"source": "loop", "step": idx},
        )

    listed = [item["checkpoint"]["id"] for item in saver.list(base)]
    assert listed == ["cp-0005", "cp-0004", "cp-0003"]

    # Late write targeting retired checkpoint cp-0001 must not resurrect it.
    retired_cfg = saver.config(
        "conv-1", "ns-1", checkpoint_id="cp-0001", event_actor=True
    )
    saver.put_writes(retired_cfg, [("out", "late")], "task-late")
    with database.connect() as db:
        count = db.execute(
            "SELECT count(*) FROM agent_checkpoints WHERE checkpoint_id='cp-0001'"
        ).fetchone()[0]
    assert count == 0


def test_active_run_checkpoints_survive_ttl_and_terminal_prunes_after_grace(
    tmp_path: Path,
) -> None:
    database = SQLiteDatabase(tmp_path)
    now = time.time()
    _seed_run(
        database,
        owner="owner-1",
        conversation_id="conv-active",
        run_id="run-active",
        status="running",
        updated_at=int(now - 3600),
    )
    _seed_run(
        database,
        owner="owner-1",
        conversation_id="conv-done",
        run_id="run-done",
        status="complete",
        updated_at=int(now - TERMINAL_GRACE_SECONDS - 60),
    )
    saver = SQLiteCheckpointSaver(database, "owner-1", ttl_seconds=1.0)
    # Seed expired rows directly so we can test active-run protection deterministically.
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for idx in range(1, 5):
            db.execute(
                "INSERT INTO agent_checkpoints VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "owner-1",
                    "conv-active",
                    "run-active",
                    f"cp-{idx:04d}",
                    None,
                    f'{{"id":"cp-{idx:04d}","channel_values":{{}}}}',
                    "{}",
                    1,
                    now - 100,
                ),
            )
        db.execute(
            "INSERT INTO agent_checkpoints VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "owner-1",
                "conv-done",
                "run-done",
                "cp-0001",
                None,
                '{"id":"cp-0001","channel_values":{}}',
                "{}",
                1,
                now + 3600,
            ),
        )
        db.execute(
            "INSERT INTO agent_checkpoints VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "owner-1",
                "conv-orphan",
                "run-orphan",
                "cp-0001",
                None,
                '{"id":"cp-0001","channel_values":{}}',
                "{}",
                1,
                now - 100,
            ),
        )

    # Active run head must remain readable despite expires_at < now.
    active_cfg = saver.config("conv-active", "run-active", event_actor=True)
    assert saver.get_tuple(active_cfg) is not None
    assert len(list(saver.list(active_cfg))) == 4

    # prune_expired deletes expired orphan scope, NOT active run.
    assert saver.prune_expired() == 1
    assert saver.get_tuple(active_cfg) is not None

    # maintain_checkpoints trims active run to RUNTIME_HISTORY and removes expired terminal run.
    removed = maintain_checkpoints(database, now=now)
    assert (
        removed == 2
    )  # 1 trimmed from active (4->3) + 1 removed from terminal
    assert [item["checkpoint"]["id"] for item in saver.list(active_cfg)] == [
        "cp-0004",
        "cp-0003",
        "cp-0002",
    ]
    done_cfg = saver.config("conv-done", "run-done", event_actor=True)
    assert saver.get_tuple(done_cfg) is None


def test_migrate_legacy_checkpoint_database_and_offline_compact_script(
    tmp_path: Path,
) -> None:
    # Build a legacy database with auto_vacuum=NONE (0).
    state_dir = tmp_path / "state"
    db_dir = state_dir / "hosted-chat"
    db_dir.mkdir(parents=True)
    db_path = db_dir / DB_NAME
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA auto_vacuum=NONE")
    conn.execute("CREATE TABLE legacy_seed(id INTEGER PRIMARY KEY)")
    conn.execute("DROP TABLE legacy_seed")
    conn.commit()
    conn.close()
    db_dir.chmod(0o700)
    db_path.chmod(0o600)

    database = SQLiteDatabase(state_dir)
    with database.connect() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 0

    assert migrate_legacy_checkpoint_database(database) is True
    with database.connect() as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    # Second run is a clean no-op.
    assert migrate_legacy_checkpoint_database(database) is False
    reclaim_free_pages(database, pages=1)

    # Verify offline compact script produces a valid incremental-vacuum copy.
    compact_copy = tmp_path / "compact.db"
    result = subprocess.run(
        [
            sys.executable,
            "scripts/compact-state-db.py",
            "--offline",
            str(db_path),
            str(compact_copy),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Verified compact copy" in result.stdout
    assert compact_copy.is_file()
    verify = sqlite3.connect(compact_copy)
    try:
        assert verify.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert verify.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    finally:
        verify.close()


@pytest.mark.asyncio
async def test_serve_checkpoint_maintenance_does_not_create_unused_db(
    tmp_path: Path,
) -> None:
    task = asyncio.create_task(serve_checkpoint_maintenance(tmp_path))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (tmp_path / "hosted-chat" / DB_NAME).exists()
