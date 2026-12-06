"""Chat-owned continuation of an explicitly started logical task/goal.

The running generation owns the continuation, not a timer or a browser tab.
A synthetic instruction is checkpointed with the model history before the
next provider request. A stopped generation never schedules another run.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Any

from .storage.database import SQLiteDatabase

_MAX_UNCHANGED_BOUNDARIES = 3


def bound_task(
    database: SQLiteDatabase,
    owner: str,
    run_id: str,
    *,
    running_only: bool = True,
) -> str | None:
    """Return the bound logical task ID for a generation run, if any."""
    with database.read_snapshot() as db:
        row = db.execute(
            "SELECT json_extract(r.state, '$.chatGoalTaskId') FROM runs r "
            "JOIN conversations c ON c.id=r.conversation_id "
            "WHERE r.id=? AND c.owner=?"
            + (" AND r.status='running'" if running_only else ""),
            (run_id, owner),
        ).fetchone()
    return str(row[0]) if row and isinstance(row[0], str) and row[0] else None


def bind(
    database: SQLiteDatabase, owner: str, run_id: str, task_id: str
) -> bool:
    """Attach a logical task ID to an active owner-scoped generation run."""
    if not task_id or not task_id.strip():
        return False
    with database.connect() as db:
        updated = db.execute(
            "UPDATE runs SET state=json_set(state, '$.chatGoalTaskId', ?) "
            "WHERE id=? AND status='running' AND conversation_id IN "
            "(SELECT id FROM conversations WHERE owner=?)",
            (task_id, run_id, owner),
        ).rowcount
    return bool(updated)


def unbind(database: SQLiteDatabase, owner: str, run_id: str) -> bool:
    """Clear any chat goal binding on an owner-scoped generation run."""
    with database.connect() as db:
        updated = db.execute(
            "UPDATE runs SET state=json_remove(state, '$.chatGoalTaskId') "
            "WHERE id=? AND conversation_id IN "
            "(SELECT id FROM conversations WHERE owner=?)",
            (run_id, owner),
        ).rowcount
    return bool(updated)


def continuation(
    database: SQLiteDatabase,
    owner: str,
    run_id: str,
    messages: list[dict[str, Any]],
    *,
    load_plan: Callable[[str], dict[str, Any] | None],
    on_stall: Callable[[str, str], None] | None = None,
) -> dict[str, Any] | None:
    """Build the next synthetic goal continuation message or pause on stall."""
    task_id = bound_task(database, owner, run_id, running_only=True)
    if not task_id:
        return None
    plan = load_plan(task_id)
    if not plan:
        return None
    steps = [
        {
            "id": step.get("id"),
            "text": step.get("text") or step.get("content"),
            "status": step.get("status"),
            "note": step.get("note"),
        }
        for step in plan.get("steps", [])
    ]
    if not steps or all(
        step["status"] in {"completed", "skipped"} for step in steps
    ):
        return None
    # Do not count genuine tool work as a stalled text-only loop even when
    # it has not reached the next milestone. Ignore incidental plan revisions.
    snapshot = {
        "task_id": task_id,
        "objective": plan.get("objective"),
        "steps": steps,
        "note": plan.get("note"),
        "answer": str(messages[-1].get("content") or "").strip()
        if messages
        else "",
    }
    signature = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    previous: list[dict[str, Any]] = []
    for message in reversed(messages):
        if message.get("role") == "tool" or message.get("tool_calls"):
            break
        if message.get("source") == "chat_goal":
            previous.append(message)
    unchanged = 0
    for message in previous:
        if message.get("goalSignature") != signature:
            break
        unchanged += 1
    if unchanged >= _MAX_UNCHANGED_BOUNDARIES:
        reason = (
            "Repeated identical replies without plan progress or tool work. "
            "Resume after addressing the blocker."
        )
        unbind(database, owner, run_id)
        if on_stall is not None:
            on_stall(task_id, reason)
        return None
    return {
        "role": "user",
        "source": "chat_goal",
        "goalSignature": signature,
        "content": (
            "Automatic Goal continuation (not a new user request). Continue working now, "
            "without waiting for another user message. Do not repeat completed work. "
            "Update the plan as work progresses; finish it when all steps are done, "
            "or block it with a concrete reason if further progress is impossible. "
            f"Use the same logical task: {task_id}\n"
            + json.dumps(
                {
                    "objective": plan.get("objective"),
                    "steps": steps,
                    "note": plan.get("note"),
                },
                ensure_ascii=False,
            )
        ),
    }
