"""Tests for single-turn message deletion and branch splicing (#473)."""

import pytest

from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


def test_delete_message_turn_splices_descendants_and_blocks_active_run(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {"title": "Chat"})["conversationId"]

    u1 = repo.add_message("alice", cid, {"role": "user", "text": "Turn 1"})
    a1 = repo.add_message(
        "alice",
        cid,
        {
            "role": "assistant",
            "text": "Reply 1",
            "parentMessageId": u1["messageId"],
        },
    )
    u2 = repo.add_message(
        "alice",
        cid,
        {
            "role": "user",
            "text": "Turn 2",
            "parentMessageId": a1["messageId"],
        },
    )
    a2 = repo.add_message(
        "alice",
        cid,
        {
            "role": "assistant",
            "text": "Reply 2",
            "parentMessageId": u2["messageId"],
        },
    )

    # Deleting via the assistant message removes the full user+assistant turn
    # and splices u2 directly onto u1's parent.
    removed = repo.delete_message_turn("alice", cid, a1["messageId"])
    assert set(removed) == {u1["messageId"], a1["messageId"]}

    surviving = repo.messages("alice", cid)["messages"]
    assert [m["messageId"] for m in surviving] == [
        u2["messageId"],
        a2["messageId"],
    ]
    assert surviving[0]["parentMessageId"] == u1["parentMessageId"]

    # Missing conversation/message raises KeyError.
    with pytest.raises(KeyError):
        repo.delete_message_turn("bob", cid, u2["messageId"])
    with pytest.raises(KeyError):
        repo.delete_message_turn("alice", cid, "missing-id")

    # Active generation blocks deletion.
    gen, _ = GenerationStore(db).begin(
        "alice", {"conversationId": cid, "text": "Turn 3", "model": "m"}
    )
    assert gen.status == "running"
    with pytest.raises(ValueError, match="during a generation"):
        repo.delete_message_turn("alice", cid, u2["messageId"])
