"""Durable automatic prompt fragments, separate from client-editable metadata."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .memory.memory import agent_partition
from .memory.memory_protection import configured_filters
from .skills.managed_skills import skill_states
from .storage.database import SQLiteDatabase
from .storage.storage import WorkspaceRepository


def _scope_identity(
    db: sqlite3.Connection,
    owner: str,
    conversation_id: str,
    authorization_id: str,
    agent: dict[str, Any] | None,
    kind: str,
) -> list[Any] | None:
    row = db.execute(
        "SELECT project_id FROM conversations WHERE id=? AND owner=?",
        (authorization_id, owner),
    ).fetchone()
    if (
        row is None
        or db.execute(
            "SELECT 1 FROM conversations WHERE id=? AND owner=?",
            (conversation_id, owner),
        ).fetchone()
        is None
    ):
        return None
    # Historical recall is project-scoped; never carry that snapshot into
    # another project or a different Agent's private memory partition.
    identity: list[Any] = [
        (agent or {}).get("id"),
        authorization_id,
        row["project_id"] if kind == "memory" else None,
        agent_partition(agent) if kind == "memory" else None,
    ]
    if kind == "skills":
        selected = (agent or {}).get("skills")
        selected_list = selected if isinstance(selected, list) else []
        if agent is None:
            skill_scope = "all"
        elif agent.get("skills_enabled") is not True:
            skill_scope = "none"
        else:
            skill_scope = agent.get("skills_scope") or (
                "selected" if selected_list else "all"
            )
        disabled = sorted(
            sid
            for sid, enabled in skill_states(db, owner).items()
            if not enabled
        )
        identity.append(
            [
                skill_scope,
                sorted({str(item) for item in selected_list})
                if skill_scope == "selected"
                else [],
                disabled,
            ]
        )
    return identity


def automatic_context(
    database: SQLiteDatabase,
    owner: str,
    conversation_id: str,
    authorization_id: str,
    agent: dict[str, Any] | None,
    kind: str,
    build: Callable[[], str],
) -> str:
    """Freeze even empty fragments. A new privacy scope gets its own snapshot.

    Build outside the write transaction because recall and Skill loading read
    the same database. The unique key and INSERT OR IGNORE choose one winner.
    Neither conversation metadata nor the public CRUD API exposes this table.
    """
    repo = WorkspaceRepository(database)
    policy = configured_filters(repo, owner)
    # A changed content policy is an intentional security boundary, not a
    # memory/Skill CRUD event. It must not replay content admitted by old rules.
    policy_digest = hashlib.sha256(
        json.dumps(policy, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    with database.read_snapshot() as db:
        identity = _scope_identity(
            db, owner, conversation_id, authorization_id, agent, kind
        )
        if identity is None:
            return ""
        scope = json.dumps([*identity, policy_digest], ensure_ascii=False)
        row = db.execute(
            "SELECT content FROM webui_prompt_snapshots "
            "WHERE conversation_id=? AND kind=? AND scope=?",
            (conversation_id, kind, scope),
        ).fetchone()
        if row is not None:
            return str(row["content"])
    content = build()
    with database.connect() as db:
        if (
            _scope_identity(
                db, owner, conversation_id, authorization_id, agent, kind
            )
            != identity
        ):
            # A concurrent project move/deletion must not freeze text from a
            # different authorization context. Retry on the next invocation.
            return ""
        db.execute(
            "INSERT OR IGNORE INTO webui_prompt_snapshots"
            "(conversation_id,kind,scope,content) VALUES(?,?,?,?)",
            (conversation_id, kind, scope, content),
        )
        saved = db.execute(
            "SELECT content FROM webui_prompt_snapshots "
            "WHERE conversation_id=? AND kind=? AND scope=?",
            (conversation_id, kind, scope),
        ).fetchone()
        return "" if saved is None else str(saved["content"])


def save_manual_skill_context(
    db: sqlite3.Connection, message_id: str, content: str
) -> None:
    """Persist frozen manual skill text for a user message turn."""
    if not content:
        return
    db.execute(
        "INSERT OR REPLACE INTO webui_manual_skill_contexts"
        "(message_id,content) VALUES(?,?)",
        (message_id, content),
    )


def load_manual_skill_context(
    db: sqlite3.Connection, message_id: str
) -> str | None:
    """Load frozen manual skill text for a user message turn, if present."""
    row = db.execute(
        "SELECT content FROM webui_manual_skill_contexts WHERE message_id=?",
        (message_id,),
    ).fetchone()
    return None if row is None else str(row["content"])
