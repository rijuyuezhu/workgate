"""Tests for conversation_titles (#502) and chat_goal (#468) runtime wiring."""

import json
from pathlib import Path

import pytest

from workgate_chat.hosted_chat import chat_goal
from workgate_chat.hosted_chat.conversation_titles import (
    TitleUpdate,
    generate_conversation_title,
)
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.providers.provider_common import ProviderConfig
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


@pytest.mark.asyncio
async def test_finish_applies_cas_title_update_and_emits_title(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    store = GenerationStore(db)
    repo = WorkspaceRepository(db)
    repo.save_setting(
        "owner-1", "user.preferences", {"conversationTitleMode": "once"}
    )
    cid = repo.create_conversation("owner-1", {"title": "New chat"})[
        "conversationId"
    ]
    gen, _ = store.begin(
        "owner-1",
        {"conversationId": cid, "text": "Explain quicksort", "model": "gpt-5"},
    )

    async def fake_stream(_profile, _messages, **_kwargs):
        yield "Quicksort Algorithm Overview"

    profile = ProviderConfig(
        "openai",
        "gpt-5",
        "https://api.openai.com/v1/chat/completions",
        "sk-x",
    )
    update = await generate_conversation_title(
        db,
        "owner-1",
        gen,
        profile,
        "Quicksort picks a pivot.",
        stream=fake_stream,
    )
    assert isinstance(update, TitleUpdate)
    assert update.title == "Quicksort Algorithm Overview"

    lease = ActorLease.claim(db, "owner-1", gen.run_id)
    assert lease is not None
    assert store.finish(
        "owner-1",
        gen.run_id,
        status="complete",
        text="Quicksort picks a pivot.",
        actor_lease=lease,
        title_update=update,
    )
    with db.read_snapshot() as conn:
        row = conn.execute(
            "SELECT title FROM conversations WHERE id=?",
            (gen.conversation_id,),
        ).fetchone()
        assert row["title"] == "Quicksort Algorithm Overview"
        event = conn.execute(
            "SELECT data FROM generation_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
            (gen.run_id,),
        ).fetchone()
        payload = json.loads(event["data"])
        assert (
            payload["conversation"]["title"] == "Quicksort Algorithm Overview"
        )


def test_chat_goal_bind_continuation_and_unbind(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    store = GenerationStore(db)
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("owner-1", {})["conversationId"]
    gen, _ = store.begin(
        "owner-1",
        {"conversationId": cid, "text": "Build widget", "model": "gpt-5"},
    )

    assert chat_goal.bind(db, "owner-1", gen.run_id, "task-abc") is True
    assert chat_goal.bound_task(db, "owner-1", gen.run_id) == "task-abc"

    prompt = chat_goal.continuation(
        db,
        "owner-1",
        gen.run_id,
        [{"role": "assistant", "content": "working"}],
        load_plan=lambda _tid: {
            "status": "in_progress",
            "steps": [
                {"id": "s1", "text": "step 1", "status": "pending"},
            ],
        },
    )
    assert prompt is not None
    assert prompt["source"] == "chat_goal"

    assert chat_goal.unbind(db, "owner-1", gen.run_id) is True
    assert chat_goal.bound_task(db, "owner-1", gen.run_id) is None
