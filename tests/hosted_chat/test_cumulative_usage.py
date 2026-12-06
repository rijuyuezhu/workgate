"""Tests for cumulative conversation usage separate from context window (#478)."""

import pytest

from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.providers.provider_common import ModelUsage
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository

OWNER = "alice"


def test_record_model_consumption_accumulates_and_survives_edits(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    repo = WorkspaceRepository(db)

    gen, _ = store.begin(OWNER, {"text": "hello", "model": "m"})
    convo = repo.conversation(OWNER, gen.conversation_id)
    assert convo is not None
    assert convo["recordedUsage"] is None

    # Unauthorized owner raises KeyError.
    with pytest.raises(KeyError):
        store.record_model_consumption(
            "bob", gen.run_id, ModelUsage("openai", 100, 20, cache_read=40)
        )

    # First call with known cache_read.
    store.record_model_consumption(
        OWNER, gen.run_id, ModelUsage("openai", 100, 20, cache_read=40)
    )
    # Second call with unknown cache_read (None) must NOT inflate cacheKnownInputTokens.
    store.record_model_consumption(
        OWNER, gen.run_id, ModelUsage("openai", 50, 10, cache_read=None)
    )

    updated = repo.conversation(OWNER, gen.conversation_id)
    assert updated is not None
    assert updated["recordedUsage"] == {
        "inputTokens": 150,
        "outputTokens": 30,
        "cacheReadTokens": 40,
        "cacheKnownInputTokens": 100,
        "calls": 2,
    }
