"""Tests for live mid-stream context compaction (#449)."""

import json
import uuid

import pytest

from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


def _seed_running_run(tmp_path, *, manual: bool = False):
    db = SQLiteDatabase(tmp_path / "chat.sqlite3")
    repo = WorkspaceRepository(db)
    store = GenerationStore(db)
    convo = repo.create_conversation("alice", {"title": "Live compaction test"})
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    state = {"manualCompaction": True} if manual else {}
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                run_id,
                convo["conversationId"],
                "running",
                json.dumps(state),
                1.0,
                1.0,
            ),
        )
    return db, store, convo["conversationId"], run_id


def test_live_compaction_request_coalesces_and_settles(tmp_path):
    _db, store, cid, run_id = _seed_running_run(tmp_path)

    first = store.request_live_compaction("alice", cid)
    second = store.request_live_compaction("alice", cid)
    assert first == second
    assert first["runId"] == run_id
    req_id = first["requestId"]

    assert store.live_compaction_request("alice", run_id) == req_id
    assert store.live_compaction_status("alice", run_id, req_id) == "pending"

    store.settle_live_compaction("alice", run_id, req_id, success=True)
    assert store.live_compaction_request("alice", run_id) is None
    assert store.live_compaction_status("alice", run_id, req_id) == "complete"

    # Unknown request IDs report failed for an owned run.
    assert store.live_compaction_status("alice", run_id, "missing") == "failed"


def test_live_compaction_rejects_manual_or_missing_active_run(tmp_path):
    _db, store, cid, _run_id = _seed_running_run(tmp_path, manual=True)
    with pytest.raises(ValueError, match="already compacting"):
        store.request_live_compaction("alice", cid)

    with pytest.raises(ValueError, match="No unique active generation"):
        store.request_live_compaction("bob", cid)

    with pytest.raises(KeyError, match="Generation not found"):
        store.live_compaction_status("bob", "unknown-run", "req-1")


def test_live_compaction_settle_failure(tmp_path):
    _db, store, cid, run_id = _seed_running_run(tmp_path)
    receipt = store.request_live_compaction("alice", cid)
    store.settle_live_compaction(
        "alice", run_id, receipt["requestId"], success=False
    )
    assert (
        store.live_compaction_status("alice", run_id, receipt["requestId"])
        == "failed"
    )
