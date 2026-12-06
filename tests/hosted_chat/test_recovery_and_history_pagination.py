"""Tests for failed chat recovery (#487) and compact history pagination (#500)."""

import json
from pathlib import Path

import pytest

from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


def test_compact_message_history_and_message_bodies(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {})["conversationId"]

    with db.connect() as conn:
        for i in range(6):
            conn.execute(
                "INSERT INTO messages(id,conversation_id,parent_id,role,text,content,metadata,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    f"m-{i}",
                    cid,
                    f"m-{i - 1}"
                    if i > 0
                    else "00000000-0000-0000-0000-000000000000",
                    "assistant" if i % 2 else "user",
                    f"body-{i} " + ("x" * 600),
                    json.dumps(
                        [
                            {
                                "type": "tool_call",
                                "tool_call": {
                                    "name": "bash",
                                    "args": {"command": "ls"},
                                    "output": "ok",
                                },
                            }
                        ]
                        if i % 2
                        else [{"type": "text", "text": f"body-{i}"}]
                    ),
                    json.dumps({"sender": "Assistant" if i % 2 else "User"}),
                    100 + i,
                    100 + i,
                ),
            )

    compact = repo.compact_message_history("alice", cid, recent=2)
    assert len(compact) == 6
    # First 4 are history stubs with metrics
    for item in compact[:4]:
        assert item["historyStub"] is True
        assert "historyMetrics" in item
        assert item["historyMetrics"]["chars"] > 0
    # Last 2 are full bodies
    for item in compact[4:]:
        assert "historyStub" not in item

    hydrated = repo.message_bodies("alice", cid, ["m-0", "m-1"])
    assert [m["messageId"] for m in hydrated] == ["m-0", "m-1"]
    assert len(hydrated[0]["text"]) > 600

    with pytest.raises(ValueError, match="1 to 100"):
        repo.message_bodies("alice", cid, [])


def test_finish_emits_request_message_and_model_endpoint_metadata(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {})["conversationId"]
    store = GenerationStore(db)
    gen, _ = store.begin(
        "alice",
        {
            "conversationId": cid,
            "text": "Retry me",
            "model": "gpt-5",
            "endpoint": "openai",
        },
    )
    lease = ActorLease.claim(db, "alice", gen.run_id)
    assert lease is not None
    assert store.finish(
        "alice",
        gen.run_id,
        status="error",
        error="Upstream 503",
        actor_lease=lease,
    )
    with db.read_snapshot() as conn:
        event = conn.execute(
            "SELECT data FROM generation_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
            (gen.run_id,),
        ).fetchone()
        payload = json.loads(event["data"])
        assert payload["requestMessage"]["messageId"] == gen.user_message_id
        assert payload["requestMessage"]["text"] == "Retry me"
        assert payload["responseMessage"]["unfinished"] is True
