"""Tests for automatic conversation title generation and CAS commits (#502)."""

import pytest

from workgate_chat.hosted_chat.conversation_titles import (
    UNTITLED,
    clean_title,
    commit_title_update,
    generate_conversation_title,
    title_preferences,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


def test_title_preferences_and_clean_title() -> None:
    assert title_preferences(None) == ("once", "")
    assert title_preferences({"conversationTitleMode": "invalid"}) == (
        "once",
        "",
    )
    assert title_preferences(
        {
            "conversationTitleMode": "every",
            "conversationTitleModel": '["openai","gpt-5"]',
        }
    ) == ("every", '["openai","gpt-5"]')
    assert clean_title('  "# Fix OAuth refresh!" \n') == "Fix OAuth refresh"
    assert clean_title("  “分布式执行器配置。” ") == "分布式执行器配置"


@pytest.mark.asyncio
async def test_generate_and_cas_commit_conversation_title(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {})["conversationId"]
    gen, _ = GenerationStore(db).begin(
        "alice",
        {
            "conversationId": cid,
            "text": "Configure OAuth refresh",
            "model": "m",
        },
    )

    async def fake_stream(_profile, _messages, *, max_tokens: int):
        del max_tokens
        yield '"OAuth refresh setup."'

    # Default mode='once' names untitled chats.
    update = await generate_conversation_title(
        db, "alice", gen, object(), "Done.", stream=fake_stream
    )
    assert update is not None
    assert update.previous.casefold() == UNTITLED.casefold()
    assert update.title == "OAuth refresh setup"
    assert commit_title_update(db, "alice", gen.conversation_id, update) is True
    convo = repo.conversation("alice", gen.conversation_id)
    assert convo is not None
    assert convo["title"] == "OAuth refresh setup"

    # CAS rejects stale update if title already changed.
    assert (
        commit_title_update(db, "alice", gen.conversation_id, update) is False
    )

    # mode='once' skips already-named chats.
    skipped = await generate_conversation_title(
        db, "alice", gen, object(), "Followup.", stream=fake_stream
    )
    assert skipped is None

    # mode='every' updates already-named chats.
    repo.save_setting(
        "alice", "user.preferences", {"conversationTitleMode": "every"}
    )

    async def updated_stream(_profile, _messages, *, max_tokens: int):
        del max_tokens
        yield "OAuth refresh & revocation"

    update2 = await generate_conversation_title(
        db, "alice", gen, object(), "Added revoke.", stream=updated_stream
    )
    assert update2 is not None
    assert update2.previous == "OAuth refresh setup"
    assert update2.title == "OAuth refresh & revocation"

    # mode='off' skips generation completely.
    repo.save_setting(
        "alice", "user.preferences", {"conversationTitleMode": "off"}
    )
    assert (
        await generate_conversation_title(
            db, "alice", gen, object(), "Off.", stream=updated_stream
        )
        is None
    )

    # Provider errors never escape.
    repo.save_setting(
        "alice", "user.preferences", {"conversationTitleMode": "every"}
    )

    async def broken_stream(_profile, _messages, *, max_tokens: int):
        del max_tokens
        raise RuntimeError("provider down")
        yield ""

    assert (
        await generate_conversation_title(
            db, "alice", gen, object(), "Err.", stream=broken_stream
        )
        is None
    )
