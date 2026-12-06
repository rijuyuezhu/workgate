"""Tests for owner-scoped message bookmarks independent of conversation tags (#463)."""

import pytest

from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


def test_message_bookmarks_crud_owner_isolation_and_cascade(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {"title": "Architecture"})[
        "conversationId"
    ]
    u1 = repo.add_message("alice", cid, {"role": "user", "text": "Question 1"})
    a1 = repo.add_message(
        "alice",
        cid,
        {
            "role": "assistant",
            "text": "Important design note",
            "parentMessageId": u1["messageId"],
        },
    )

    saved = repo.save_message_bookmark(
        "alice", a1["messageId"], title="  Design decision  "
    )
    assert saved["messageId"] == a1["messageId"]
    assert saved["conversationId"] == cid
    assert saved["title"] == "Design decision"
    assert saved["preview"] == "Important design note"
    assert saved["conversationTitle"] == "Architecture"

    # Re-saving without title preserves existing title.
    kept = repo.save_message_bookmark("alice", a1["messageId"])
    assert kept["title"] == "Design decision"

    assert len(repo.list_message_bookmarks("alice")) == 1
    assert repo.list_message_bookmarks("bob") == []

    # Cross-owner bookmark attempt fails with KeyError.
    with pytest.raises(KeyError):
        repo.save_message_bookmark("bob", a1["messageId"], title="Steal")
    with pytest.raises(ValueError, match="Invalid bookmark title"):
        repo.save_message_bookmark("alice", a1["messageId"], title="x" * 257)

    # Deleting the turn cascades bookmark deletion.
    repo.delete_message_turn("alice", cid, a1["messageId"])
    assert repo.list_message_bookmarks("alice") == []
    assert repo.delete_message_bookmark("alice", a1["messageId"]) == {
        "deleted": True
    }
