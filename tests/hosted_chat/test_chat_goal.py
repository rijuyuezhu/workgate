"""Tests for chat-owned logical goal continuation and stall detection (#468)."""

from workgate_chat.hosted_chat.chat_goal import (
    bind,
    bound_task,
    continuation,
    unbind,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase

OWNER = "alice"


def test_chat_goal_bind_continuation_and_stall_pause(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    gen, _ = store.begin(OWNER, {"text": "run goal", "model": "m"})

    assert bound_task(db, OWNER, gen.run_id) is None
    assert bind(db, OWNER, gen.run_id, "   ") is False
    assert bind(db, "bob", gen.run_id, "task_1") is False
    assert bind(db, OWNER, gen.run_id, "task_1") is True
    assert bound_task(db, OWNER, gen.run_id) == "task_1"

    plan = {
        "objective": "Ship feature",
        "note": "stay focused",
        "steps": [
            {"id": "s1", "content": "Implement", "status": "in_progress"},
            {"id": "s2", "text": "Verify", "status": "pending"},
        ],
    }

    # Missing plan returns None.
    assert (
        continuation(db, OWNER, gen.run_id, [], load_plan=lambda _tid: None)
        is None
    )

    # Active plan yields synthetic user continuation with goalSignature.
    msg1 = continuation(
        db,
        OWNER,
        gen.run_id,
        [{"role": "assistant", "content": "working on it"}],
        load_plan=lambda _tid: plan,
    )
    assert msg1 is not None
    assert msg1["role"] == "user"
    assert msg1["source"] == "chat_goal"
    assert "task_1" in msg1["content"]
    sig = msg1["goalSignature"]

    # Tool work resets the unchanged-boundary counter.
    history_with_tool = [
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "tool", "content": "ok"},
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "assistant", "content": "working on it"},
    ]
    assert (
        continuation(
            db,
            OWNER,
            gen.run_id,
            history_with_tool,
            load_plan=lambda _tid: plan,
        )
        is not None
    )

    # Three consecutive identical text-only boundaries trigger stall pause & unbind.
    stalled: list[tuple[str, str]] = []
    stalled_history = [
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "user", "source": "chat_goal", "goalSignature": sig},
        {"role": "assistant", "content": "working on it"},
    ]
    assert (
        continuation(
            db,
            OWNER,
            gen.run_id,
            stalled_history,
            load_plan=lambda _tid: plan,
            on_stall=lambda tid, reason: stalled.append((tid, reason)),
        )
        is None
    )
    assert len(stalled) == 1 and stalled[0][0] == "task_1"
    assert bound_task(db, OWNER, gen.run_id) is None

    # Completed plan returns None even when bound.
    assert bind(db, OWNER, gen.run_id, "task_done") is True
    done_plan = {
        "objective": "Done",
        "steps": [{"id": "s1", "content": "All done", "status": "completed"}],
    }
    assert (
        continuation(
            db, OWNER, gen.run_id, [], load_plan=lambda _tid: done_plan
        )
        is None
    )
    assert unbind(db, OWNER, gen.run_id) is True
    assert bound_task(db, OWNER, gen.run_id, running_only=False) is None
