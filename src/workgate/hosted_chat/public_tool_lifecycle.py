"""Public, metadata-only tool lifecycle at the durable root loop boundary."""

import json
import sqlite3

from .generation_protocol import EVENT_LIMIT, NATIVE_TOOL_EVENT


def publish_checkpoint_tools(
    db: sqlite3.Connection,
    run_id: str,
    previous: dict | None,
    current: dict,
) -> None:
    row = db.execute(
        "SELECT state,conversation_id FROM runs WHERE id=?", (run_id,)
    ).fetchone()
    state = json.loads(row["state"])
    if (
        not state.get("modelHistoryBoundary")
        or state.get("manualCompaction")
        or state.get("completionWakeupTaskId")
        or state.get("detachedTaskId")
    ):
        return
    before = previous["pending_calls"] if previous else []
    prior_turn = previous["model_turn"] if previous else None
    results: dict[str, bool] = {}
    after = current["pending_calls"]
    turn = current["model_turn"]
    if after and (not before or prior_turn != turn):
        calls, settled = after, False
    elif before and not after and prior_turn == turn:
        # Only report calls with a canonical tool message in this batch.
        # A result is settled, not necessarily successful.
        for message in reversed(current["messages"]):
            if message.get("role") == "assistant":
                break
            if message.get("role") == "tool" and isinstance(
                message.get("tool_call_id"), str
            ):
                results[message["tool_call_id"]] = (
                    message.get("is_error") is True
                )
        calls, settled = before, True
    else:
        return
    count = db.execute(
        "SELECT count(*) FROM generation_events WHERE run_id=?", (run_id,)
    ).fetchone()[0]
    if count + len(calls) > EVENT_LIMIT:
        return  # Presentation cannot prevent durable effect settlement.
    for index, call in enumerate(calls):
        if settled and call["call_id"] not in results:
            continue
        event = {
            "event": NATIVE_TOOL_EVENT,
            "data": {
                "conversationId": row["conversation_id"],
                "responseMessageId": state["responseMessageId"],
                "stepId": f"native:{turn}:{index}",
                "toolCallId": call["call_id"],
                "name": call["name"],
                "settled": settled,
                **({"failed": results[call["call_id"]]} if settled else {}),
            },
        }
        db.execute(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            (
                run_id,
                json.dumps(event, ensure_ascii=False, separators=(",", ":")),
            ),
        )
