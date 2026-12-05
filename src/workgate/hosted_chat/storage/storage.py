"""Conversation, project, agent and message persistence in the controller DB.

The repository speaks in LibreChat's camelCase identifiers and preserves
unknown non-private fields to avoid destroying information during migrations.
"""

import base64
import json
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

from ..attachments.attachment_history import (
    response_attachments,
    visible_response_attachments,
)
from .database import SQLiteDatabase


def _stamp(value: int | float) -> str:
    return (
        datetime.fromtimestamp(value, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _now() -> int:
    return time.time_ns() // 1000


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(value: str | bytes) -> dict:
    parsed = json.loads(value)
    return parsed if isinstance(parsed, dict) else {}


def _like_pattern(value: str) -> str:
    return (
        "%"
        + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        + "%"
    )


def _cursor_encode(timestamp: int, identifier: str) -> str:
    return base64.urlsafe_b64encode(
        _json({"stamp": timestamp, "id": identifier}).encode()
    ).decode()


def _cursor_decode(cursor: str | None) -> tuple[int, str] | None:
    if cursor is None:
        return None
    try:
        if len(cursor) > 4096:
            raise ValueError("Invalid pagination cursor")
        data = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        )
        stamp, identifier = data["stamp"], data["id"]
        if (
            type(stamp) is not int
            or not 0 <= stamp <= 2**63 - 1
            or not isinstance(identifier, str)
            or not identifier
        ):
            raise ValueError("Invalid pagination cursor")
        return stamp, identifier
    except (
        ValueError,
        KeyError,
        UnicodeDecodeError,
        TypeError,
        OverflowError,
    ) as exc:
        raise ValueError("Invalid pagination cursor") from exc


_CONVERSATION_SORTS = {
    "updatedAt": "updated_at",
    "createdAt": "created_at",
    "title": "title COLLATE NOCASE",
    "archivedAt": "coalesce(json_extract(metadata,'$._archivedAtUs'),updated_at)",
}


_PROJECT_SORTS = {
    "updatedAt": "updated_at",
    "createdAt": "created_at",
    "name": "name COLLATE NOCASE",
    "lastConversationAt": "coalesce(last_conversation_at,updated_at)",
}

# Every project projection shares these owner-scoped aggregates. The last id
# and timestamp use the same deterministic ordering, including ties.
_PROJECT_ROWS = (
    "SELECT p.*, "
    "(SELECT COUNT(*) FROM conversations c WHERE c.owner=p.owner AND c.project_id=p.id) AS conversation_count, "
    "(SELECT c.updated_at FROM conversations c WHERE c.owner=p.owner AND c.project_id=p.id "
    "ORDER BY c.updated_at DESC,c.id DESC LIMIT 1) AS last_conversation_at, "
    "(SELECT c.id FROM conversations c WHERE c.owner=p.owner AND c.project_id=p.id "
    "ORDER BY c.updated_at DESC,c.id DESC LIMIT 1) AS last_conversation_id FROM projects p"
)


def _workspace_cursor(cursor, sort_by, direction):
    if cursor is None:
        return None
    if sort_by == "updatedAt" and direction == "desc":
        return _cursor_decode(cursor)
    try:
        if len(cursor) > 4096:
            raise ValueError("Invalid workspace cursor")
        data = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        )
        key, identifier = data["key"], data["id"]
        valid = (
            isinstance(key, str) and len(key) <= 500
            if sort_by in {"title", "name"}
            else type(key) is int and 0 <= key <= 2**63 - 1
        )
        if not (
            valid
            and data["sort"] == sort_by
            and data["direction"] == direction
            and isinstance(identifier, str)
            and identifier
        ):
            raise ValueError("Invalid workspace cursor")
        return key, identifier
    except (
        ValueError,
        KeyError,
        TypeError,
        UnicodeDecodeError,
        OverflowError,
    ) as exc:
        raise ValueError("Invalid workspace cursor") from exc


def _encode_workspace_cursor(row, sort_by, direction):
    if sort_by == "updatedAt" and direction == "desc":
        return _cursor_encode(row["updated_at"], row["id"])
    return base64.urlsafe_b64encode(
        _json(
            {
                "key": row["_sort_key"],
                "id": row["id"],
                "sort": sort_by,
                "direction": direction,
            }
        ).encode()
    ).decode()


_HISTORY_METRICS_LIMIT = 8192
_history_metrics_cache: OrderedDict[tuple[str, str, int], dict] = OrderedDict()
_history_metrics_lock = threading.Lock()


class WorkspaceRepository:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    @staticmethod
    def _validate_tags(db: Any, owner: str, tags: object) -> list[str]:
        if (
            not isinstance(tags, list)
            or len(tags) > 100
            or any(
                not isinstance(tag, str) or not 1 <= len(tag) <= 128
                for tag in tags
            )
        ):
            raise ValueError("Invalid conversation tags")
        unique = list(dict.fromkeys(tags))
        for tag in unique:
            if not db.execute(
                "SELECT 1 FROM webui_tags WHERE owner=? AND tag=?", (owner, tag)
            ).fetchone():
                raise ValueError("Unknown bookmark")
        return unique

    @staticmethod
    def _validate_references(db: Any, owner: str, values: dict) -> None:
        for key, table in (("projectId", "projects"), ("agent_id", "agents")):
            ident = values.get(key)
            if ident is not None and (
                not isinstance(ident, str)
                or not db.execute(
                    f"SELECT 1 FROM {table} WHERE id=? AND owner=?",
                    (ident, owner),
                ).fetchone()
            ):
                raise KeyError(f"Unknown {key}")

    @staticmethod
    def _convo(row: Any) -> dict:
        data = _decode(row["metadata"])
        archived_at = data.pop("_archivedAtUs", row["updated_at"])
        data.update(
            archivedAt=_stamp(archived_at / 1_000_000)
            if row["archived"]
            else None,
            conversationId=row["id"],
            title=row["title"],
            projectId=row["project_id"],
            chatProjectId=row["project_id"],
            agent_id=row["agent_id"],
            model=row["model"],
            endpoint=row["endpoint"],
            isArchived=bool(row["archived"]),
            pinned=bool(row["pinned"]),
            createdAt=_stamp(row["created_at"] / 1_000_000),
            updatedAt=_stamp(row["updated_at"] / 1_000_000),
        )
        # Retained convoSchema permits an absent Agent but rejects null.
        if row["agent_id"] is None:
            data.pop("agent_id", None)
        return data

    @staticmethod
    def _project(row: Any) -> dict:
        data = _decode(row["metadata"])
        data.update(
            _id=row["id"],
            id=row["id"],
            user=row["owner"],
            name=row["name"],
            description=row["description"],
            conversationCount=row["conversation_count"],
            lastConversationAt=(
                _stamp(row["last_conversation_at"] / 1_000_000)
                if row["last_conversation_at"] is not None
                else None
            ),
            lastConversationId=row["last_conversation_id"],
            createdAt=_stamp(row["created_at"] / 1_000_000),
            updatedAt=_stamp(row["updated_at"] / 1_000_000),
        )
        return data

    @staticmethod
    def _message(row: Any) -> dict:
        data = _decode(row["metadata"])
        data.update(
            messageId=row["id"],
            conversationId=row["conversation_id"],
            parentMessageId=row["parent_id"],
            role=row["role"],
            text=row["text"],
            createdAt=_stamp(row["created_at"] / 1_000_000),
            updatedAt=_stamp(row["updated_at"] / 1_000_000),
        )
        content = json.loads(row["content"])
        if isinstance(content, (dict, list)) and content:
            data["content"] = content
        return data

    def create_conversation(self, owner: str, payload: dict) -> dict:
        conversation_id = str(payload.get("conversationId") or uuid.uuid4())
        title = str(payload.get("title") or "New chat")[:500]
        metadata = {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "conversationId",
                "title",
                "projectId",
                "agent_id",
                "model",
                "endpoint",
                "isArchived",
                "pinned",
            }
        }
        now = _now()
        metadata.pop("_archivedAtUs", None)
        if payload.get("isArchived"):
            metadata["_archivedAtUs"] = now
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM active_subagent_threads WHERE thread_id=?",
                (conversation_id,),
            ).fetchone():
                raise PermissionError("Child conversation is read-only")
            self._validate_references(db, owner, payload)
            if "tags" in payload:
                metadata["tags"] = self._validate_tags(
                    db, owner, payload["tags"]
                )
            existing = db.execute(
                "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if existing:
                raise ValueError("Conversation already exists")
            db.execute(
                "INSERT INTO conversations(id,owner,title,project_id,agent_id,model,endpoint,archived,pinned,metadata,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    conversation_id,
                    owner,
                    title,
                    payload.get("projectId"),
                    payload.get("agent_id"),
                    payload.get("model"),
                    payload.get("endpoint"),
                    int(bool(payload.get("isArchived"))),
                    int(bool(payload.get("pinned"))),
                    _json(metadata),
                    now,
                    now,
                ),
            )
            return self._convo(
                db.execute(
                    "SELECT * FROM conversations WHERE id=?", (conversation_id,)
                ).fetchone()
            )

    def conversation(self, owner: str, conversation_id: str) -> dict | None:
        with self.database.connect() as db:
            row = db.execute(
                "SELECT * FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone()
            if row is None:
                return None
            result = self._convo(row)
            usage = db.execute(
                "SELECT * FROM webui_conversation_usage WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            result["recordedUsage"] = (
                {
                    "inputTokens": usage["input_tokens"],
                    "outputTokens": usage["output_tokens"],
                    "cacheReadTokens": usage["cache_read_tokens"],
                    "cacheKnownInputTokens": usage["cache_known_input_tokens"],
                    "calls": usage["calls"],
                }
                if usage
                else None
            )
            return result

    def conversations(
        self,
        owner: str,
        *,
        archived: bool = False,
        pinned: bool = False,
        project_id: str | None = None,
        search: str | None = None,
        tags: list[str] | None = None,
        cursor: str | None = None,
        limit: int = 25,
        sort_by: str = "updatedAt",
        sort_direction: str = "desc",
    ) -> dict:
        if sort_by not in _CONVERSATION_SORTS or sort_direction not in {
            "asc",
            "desc",
        }:
            raise ValueError("Invalid conversation sort")
        if sort_by == "archivedAt" and not archived:
            raise ValueError("Archive sort requires archived conversations")
        sort_key = _CONVERSATION_SORTS[sort_by]
        direction = sort_direction.upper()
        comparison = ">" if sort_direction == "asc" else "<"
        limit = max(1, min(int(limit), 100))
        filters = ["owner=?", "archived=?"]
        params: list[Any] = [owner, int(archived)]
        if pinned:
            filters.append("pinned=1")
        if project_id == "unassigned":
            filters.append("project_id IS NULL")
        elif project_id:
            filters.append("project_id=?")
            params.append(project_id)
        if tags:
            # Bookmark filtering must happen before cursor pagination. JSON
            # array membership avoids substring/LIKE wildcard collisions.
            # Multiple selected bookmarks are an OR filter, matching the
            # conversation sidebar's existing filter semantics.
            placeholders = ",".join("?" for _ in tags)
            filters.append(
                "EXISTS (SELECT 1 FROM json_each(conversations.metadata, '$.tags') "
                f"WHERE json_each.value IN ({placeholders}))"
            )
            params.extend(tags)
        if search:
            escaped = (
                search.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            filters.append(
                "(title LIKE ? ESCAPE '\\' OR id IN "
                "(SELECT conversation_id FROM messages WHERE text LIKE ? ESCAPE '\\'))"
            )
            params += [f"%{escaped}%", f"%{escaped}%"]
        last = _workspace_cursor(cursor, sort_by, sort_direction)
        if last:
            filters.append(
                f"({sort_key} {comparison} ? OR ({sort_key} = ? AND id {comparison} ?))"
            )
            params.extend([last[0], last[0], last[1]])
        sql = (
            f"SELECT *,{sort_key} AS _sort_key FROM conversations WHERE "
            + " AND ".join(filters)
            + f" ORDER BY {sort_key} {direction}, id {direction} LIMIT ?"
        )
        with self.database.connect() as db:
            rows = db.execute(sql, [*params, limit + 1]).fetchall()
        has_next = len(rows) > limit
        result = rows[:limit]
        return {
            "conversations": [self._convo(r) for r in result],
            "nextCursor": _encode_workspace_cursor(
                result[-1], sort_by, sort_direction
            )
            if has_next and result
            else None,
        }

    def update_conversation(
        self, owner: str, conversation_id: str, changes: dict
    ) -> dict | None:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._update_conversation(
                db, owner, conversation_id, changes
            )

    def _update_conversation(
        self, db: Any, owner: str, conversation_id: str, changes: dict
    ) -> dict | None:
        allowed = {
            "title": "title",
            "projectId": "project_id",
            "agent_id": "agent_id",
            "model": "model",
            "endpoint": "endpoint",
            "isArchived": "archived",
            "pinned": "pinned",
        }
        if db.execute(
            "SELECT 1 FROM active_subagent_threads WHERE thread_id=? AND owner=?",
            (conversation_id, owner),
        ).fetchone():
            raise PermissionError("Child conversation is read-only")
        row = db.execute(
            "SELECT * FROM conversations WHERE id=? AND owner=?",
            (conversation_id, owner),
        ).fetchone()
        if row is None:
            return None
        self._validate_references(db, owner, changes)
        updates = {
            allowed[k]: int(bool(v)) if k in {"isArchived", "pinned"} else v
            for k, v in changes.items()
            if k in allowed
        }
        metadata = _decode(row["metadata"])
        metadata.update(
            {
                key: value
                for key, value in changes.items()
                if key not in allowed
                and key not in {"conversationId", "_archivedAtUs"}
            }
        )
        if "tags" in changes:
            metadata["tags"] = self._validate_tags(db, owner, changes["tags"])
        now = _now()
        if "isArchived" in changes:
            if changes["isArchived"]:
                if not row["archived"]:
                    metadata["_archivedAtUs"] = now
                else:
                    metadata.setdefault("_archivedAtUs", row["updated_at"])
            else:
                metadata.pop("_archivedAtUs", None)
        elif row["archived"] and "_archivedAtUs" not in metadata:
            metadata["_archivedAtUs"] = row["updated_at"]
        updates["metadata"] = _json(metadata)
        updates["updated_at"] = now
        values = list(updates.values())
        db.execute(
            "UPDATE conversations SET "
            + ",".join(f"{name}=?" for name in updates)
            + " WHERE id=? AND owner=?",
            [*values, conversation_id, owner],
        )
        return self._convo(
            db.execute(
                "SELECT * FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone()
        )

    def assign_project(
        self, owner: str, conversation_id: str, project_id: str | None
    ) -> dict:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT project_id FROM conversations WHERE owner=? AND id=?",
                (owner, conversation_id),
            ).fetchone()
            if previous is None:
                raise KeyError("Conversation not found")
            updated = self._update_conversation(
                db, owner, conversation_id, {"projectId": project_id}
            )
            if updated is None:
                raise KeyError("Conversation not found")
            return {
                "conversation": updated,
                "previousProjectId": previous["project_id"],
                "projectId": updated["projectId"],
            }

    def delete_conversation(
        self, owner: str, conversation_id: str, *, require_idle: bool = False
    ) -> bool:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                require_idle
                and db.execute(
                    "SELECT 1 FROM runs r JOIN conversations c ON c.id=r.conversation_id WHERE c.owner=? AND c.id=? AND r.status IN ('running','requires_action')",
                    (owner, conversation_id),
                ).fetchone()
            ):
                raise PermissionError(
                    "Abort the active generation before deleting its conversation"
                )
            if db.execute(
                "SELECT 1 FROM active_subagent_threads WHERE thread_id=? AND owner=? AND active=1",
                (conversation_id, owner),
            ).fetchone():
                raise PermissionError("Child conversation is read-only")
            if db.execute(
                "SELECT 1 FROM subagent_tasks WHERE owner=? AND parent_conversation_id=? AND status='running'",
                (owner, conversation_id),
            ).fetchone():
                raise PermissionError(
                    "Conversation has running detached children"
                )
            if db.execute(
                "SELECT 1 FROM agent_event_bindings b JOIN active_subagent_threads a ON a.owner=b.owner AND a.thread_id=b.conversation_id AND a.active=1 "
                "WHERE b.owner=? AND b.parent_conversation_id=?",
                (owner, conversation_id),
            ).fetchone():
                raise PermissionError("Conversation has active event bindings")
            result = db.execute(
                "DELETE FROM conversations WHERE owner=? AND id=?",
                (owner, conversation_id),
            )
            return result.rowcount > 0

    def unread(self, owner: str) -> dict[str, str]:
        with self.database.read_snapshot() as db:
            return {
                row["id"]: row["unread_marker"]
                for row in db.execute(
                    "SELECT id,unread_marker FROM conversations WHERE owner=? AND unread_marker IS NOT NULL",
                    (owner,),
                )
            }

    def set_unread(
        self,
        owner: str,
        conversation_id: str,
        *,
        unread: bool,
        expected: str | None = None,
    ) -> str | None:
        """A read acknowledgment cannot erase a newer generation's marker."""
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT unread_marker FROM conversations WHERE owner=? AND id=?",
                (owner, conversation_id),
            ).fetchone()
            if row is None:
                raise KeyError("Conversation not found")
            marker = row["unread_marker"]
            if unread:
                marker = "manual:" + uuid.uuid4().hex
            elif marker == expected:
                marker = None
            db.execute(
                "UPDATE conversations SET unread_marker=? WHERE owner=? AND id=?",
                (marker, owner, conversation_id),
            )
            return marker

    def add_message(
        self, owner: str, conversation_id: str, payload: dict
    ) -> dict:
        message_id = str(payload.get("messageId") or uuid.uuid4())
        metadata = {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "messageId",
                "conversationId",
                "parentMessageId",
                "role",
                "text",
                "content",
            }
        }
        now = _now()
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM active_subagent_threads WHERE thread_id=?",
                (conversation_id,),
            ).fetchone():
                raise PermissionError("Child conversation is read-only")
            if not db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone():
                raise KeyError("Conversation not found")
            db.execute(
                "INSERT INTO messages(id,conversation_id,parent_id,role,text,content,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    message_id,
                    conversation_id,
                    payload.get("parentMessageId"),
                    str(payload.get("role", "user")),
                    str(payload.get("text") or ""),
                    _json(payload.get("content") or {}),
                    _json(metadata),
                    now,
                    now,
                ),
            )
            db.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?",
                (now, conversation_id),
            )
            return self._message(
                db.execute(
                    "SELECT * FROM messages WHERE id=?", (message_id,)
                ).fetchone()
            )

    @staticmethod
    def _bookmark_record(row) -> dict:
        return {
            "messageId": row["message_id"],
            "conversationId": row["conversation_id"],
            "title": row["title"],
            "preview": row["preview"],
            "role": row["role"],
            "conversationTitle": row["conversation_title"],
            "createdAt": _stamp(row["created_at"] / 1_000_000),
        }

    def list_message_bookmarks(self, owner: str) -> list[dict]:
        """List personal message bookmarks for one owner, newest first."""
        with self.database.read_snapshot() as db:
            rows = db.execute(
                "SELECT b.message_id, b.title, b.created_at, m.conversation_id, "
                "m.role, substr(m.text, 1, 500) AS preview, "
                "c.title AS conversation_title "
                "FROM webui_message_bookmarks b "
                "JOIN messages m ON m.id=b.message_id "
                "JOIN conversations c ON c.id=m.conversation_id AND c.owner=b.owner "
                "WHERE b.owner=? ORDER BY b.created_at DESC, b.message_id",
                (owner,),
            ).fetchall()
            return [self._bookmark_record(row) for row in rows]

    def save_message_bookmark(
        self, owner: str, message_id: str, *, title: str | None = None
    ) -> dict:
        """Create or update a personal bookmark for an owner-visible message."""
        if title is not None and (
            not isinstance(title, str) or len(title) > 256
        ):
            raise ValueError("Invalid bookmark title")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                "WHERE m.id=? AND c.owner=?",
                (message_id, owner),
            ).fetchone():
                raise KeyError("Message not found")
            db.execute(
                "INSERT INTO webui_message_bookmarks(owner,message_id,title,created_at) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(owner,message_id) DO UPDATE SET title=COALESCE(?,title)",
                (
                    owner,
                    message_id,
                    (title or "").strip(),
                    _now(),
                    title.strip() if title is not None else None,
                ),
            )
            row = db.execute(
                "SELECT b.message_id, b.title, b.created_at, m.conversation_id, "
                "m.role, substr(m.text, 1, 500) AS preview, "
                "c.title AS conversation_title "
                "FROM webui_message_bookmarks b "
                "JOIN messages m ON m.id=b.message_id "
                "JOIN conversations c ON c.id=m.conversation_id AND c.owner=b.owner "
                "WHERE b.owner=? AND b.message_id=?",
                (owner, message_id),
            ).fetchone()
            return self._bookmark_record(row)

    def delete_message_bookmark(self, owner: str, message_id: str) -> dict:
        """Delete one owner-scoped message bookmark idempotently."""
        with self.database.connect() as db:
            db.execute(
                "DELETE FROM webui_message_bookmarks WHERE owner=? AND message_id=?",
                (owner, message_id),
            )
        return {"deleted": True}

    def delete_message_turn(
        self, owner: str, conversation_id: str, message_id: str
    ) -> list[str]:
        """Remove one user prompt and its assistant replies, splicing surviving branches."""
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone():
                raise KeyError("Conversation not found")
            rows = db.execute(
                "SELECT id,parent_id,role,text,content,metadata FROM messages WHERE conversation_id=?",
                (conversation_id,),
            ).fetchall()
            by_id = {row["id"]: row for row in rows}
            selected = by_id.get(message_id)
            if selected is None:
                raise KeyError("Message not found")
            prompt = (
                selected
                if selected["role"] == "user"
                else by_id.get(selected["parent_id"])
            )
            if prompt is None or prompt["role"] != "user":
                raise ValueError("Message is not part of a user turn")
            if db.execute(
                "SELECT 1 FROM runs WHERE conversation_id=? AND status IN ('running','requires_action')",
                (conversation_id,),
            ).fetchone():
                raise ValueError("Cannot delete a turn during a generation")
            removed = {
                prompt["id"],
                *(
                    row["id"]
                    for row in rows
                    if row["parent_id"] == prompt["id"]
                    and row["role"] == "assistant"
                ),
            }
            children: dict[str, list[str]] = {}
            for row in rows:
                children.setdefault(row["parent_id"], []).append(row["id"])
            affected = set(removed)
            pending = list(removed)
            while pending:
                for child in children.get(pending.pop(), []):
                    if child not in affected:
                        affected.add(child)
                        pending.append(child)

            for ident in removed:
                db.execute(
                    "UPDATE runs SET state=json_set(state,'$.historyDeleted',json('true')) "
                    "WHERE conversation_id=? AND (json_extract(state,'$.responseMessageId')=? "
                    "OR (json_extract(state,'$.userMessageId')=? "
                    "AND coalesce(json_extract(state,'$.manualCompaction'),0)=0))",
                    (conversation_id, ident, ident),
                )
                db.execute(
                    "UPDATE messages SET parent_id=? WHERE conversation_id=? AND parent_id=?",
                    (prompt["parent_id"], conversation_id, ident),
                )
                db.execute(
                    "DELETE FROM messages WHERE conversation_id=? AND id=?",
                    (conversation_id, ident),
                )

            for ident in affected - removed:
                row = by_id[ident]
                content = json.loads(row["content"])
                metadata = _decode(row["metadata"])
                filtered = (
                    [
                        part
                        for part in content
                        if not isinstance(part, dict)
                        or part.get("type") != "summary"
                    ]
                    if isinstance(content, list)
                    else content
                )
                if filtered != content or "summary" in metadata:
                    for key in ("summary", "summaryTokenCount", "tokenCount"):
                        metadata.pop(key, None)
                    db.execute(
                        "UPDATE messages SET content=?,metadata=? WHERE id=?",
                        (_json(filtered), _json(metadata), ident),
                    )
                    for run in db.execute(
                        "SELECT id,state FROM runs WHERE conversation_id=? "
                        "AND json_extract(state,'$.responseMessageId')=?",
                        (conversation_id, ident),
                    ).fetchall():
                        state = json.loads(run["state"])
                        state.pop("summaryCheckpoint", None)
                        db.execute(
                            "UPDATE runs SET state=? WHERE id=?",
                            (_json(state), run["id"]),
                        )
            return sorted(removed)

    def messages(
        self,
        owner: str,
        conversation_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict:
        limit = max(1, min(int(limit), 200))
        with self.database.read_snapshot() as db:
            if not db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone():
                raise KeyError("Conversation not found")
            params: list[Any] = [conversation_id]
            where = "conversation_id=?"
            previous = _cursor_decode(cursor)
            if previous is not None:
                where += " AND (created_at < ? OR (created_at=? AND id < ?))"
                params.extend([previous[0], previous[0], previous[1]])
            rows = db.execute(
                f"SELECT * FROM messages WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ?",
                [*params, limit + 1],
            ).fetchall()
            has_next = len(rows) > limit
            page = rows[:limit]
            messages = self._project_messages(db, owner, list(reversed(page)))
        return {
            "messages": messages,
            "nextCursor": _cursor_encode(page[-1]["created_at"], page[-1]["id"])
            if has_next
            else None,
        }

    def message(
        self, owner: str, conversation_id: str, message_id: str
    ) -> dict:
        with self.database.read_snapshot() as db:
            row = db.execute(
                "SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                "WHERE c.owner=? AND c.id=? AND m.id=?",
                (owner, conversation_id, message_id),
            ).fetchone()
            if row is None:
                raise KeyError("Message not found")
            return self._project_messages(db, owner, [row])[0]

    def _project_messages(self, db: Any, owner: str, rows: list) -> list[dict]:
        current = response_attachments(
            db, owner, [row["id"] for row in rows if row["role"] == "assistant"]
        )
        messages = []
        for row in rows:
            message = self._message(row)
            if row["role"] == "assistant" and (
                row["id"] in current or "attachments" in message
            ):
                message["attachments"] = visible_response_attachments(
                    current.get(row["id"], []), message.get("attachments")
                )
            messages.append(message)
        return messages

    @staticmethod
    def _history_metrics(text: str, content: str) -> dict:
        """Mirror the UI's character-based context estimate without transferring bodies."""

        def length(value: str) -> int:
            return len(value.encode("utf-16-le", errors="surrogatepass")) // 2

        parts = json.loads(content)
        chars = length(text)
        tool_chars = result_chars = 0
        if isinstance(parts, list) and parts:
            chars = 0
            for part in parts:
                if not isinstance(part, dict) or part.get("type") in (
                    "think",
                    "error",
                ):
                    continue
                if part.get("type") == "tool_call":
                    call = part.get("tool_call")
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name")
                    args = call.get("args")
                    output = call.get("output")
                    name_chars = length(name) if isinstance(name, str) else 0
                    args_chars = (
                        length(args)
                        if isinstance(args, str)
                        else length(
                            json.dumps(
                                args,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        )
                        if args is not None
                        else 0
                    )
                    output_chars = (
                        length(output) if isinstance(output, str) else 0
                    )
                    chars += name_chars + args_chars + output_chars
                    tool_chars += name_chars + args_chars + output_chars
                    if "args" in call and args is None:
                        tool_chars += 4
                    result_chars += output_chars
                else:
                    value = part.get("text")
                    if isinstance(value, dict):
                        value = value.get("value")
                    if isinstance(value, str):
                        chars += length(value)
        return {
            "chars": chars,
            "toolChars": tool_chars,
            "resultChars": result_chars,
        }

    def compact_message_history(
        self, owner: str, conversation_id: str, recent: int = 30
    ) -> list[dict]:
        """Keep branch topology and usage metadata, defer historical assistant bodies."""
        recent = max(1, min(int(recent), 100))
        with self.database.read_snapshot() as db:
            if not db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone():
                raise KeyError("Conversation not found")
            rows = db.execute(
                """
                WITH recent AS (
                    SELECT id FROM messages WHERE conversation_id=?
                    ORDER BY created_at DESC,id DESC LIMIT ?
                )
                SELECT m.id,m.conversation_id,m.parent_id,m.role,m.metadata,
                       m.created_at,m.updated_at,
                       CASE WHEN r.id IS NULL
                            THEN substr(m.text,1,512) ELSE m.text END AS text,
                       CASE WHEN r.id IS NULL
                            THEN '{}' ELSE m.content END AS content,
                       (r.id IS NULL) AS history_stub
                FROM messages m LEFT JOIN recent r ON r.id=m.id
                WHERE m.conversation_id=? ORDER BY m.created_at,m.id
                """,
                (conversation_id, recent, conversation_id),
            ).fetchall()
            full_rows = [row for row in rows if not row["history_stub"]]
            full = {
                message["messageId"]: message
                for message in self._project_messages(db, owner, full_rows)
            }
            metrics: dict[str, dict] = {}
            missing: list[str] = []
            database_key = str(self.database.path)
            with _history_metrics_lock:
                for row in rows:
                    if not row["history_stub"]:
                        continue
                    key = (database_key, row["id"], row["updated_at"])
                    cached = _history_metrics_cache.get(key)
                    if cached is None:
                        missing.append(row["id"])
                    else:
                        metrics[row["id"]] = cached
                        _history_metrics_cache.move_to_end(key)
            for start in range(0, len(missing), 100):
                ids = missing[start : start + 100]
                placeholders = ",".join("?" for _ in ids)
                for old in db.execute(
                    f"SELECT id,text,content,updated_at FROM messages "
                    f"WHERE conversation_id=? AND id IN ({placeholders})",
                    [conversation_id, *ids],
                ):
                    counts = self._history_metrics(old["text"], old["content"])
                    metrics[old["id"]] = counts
                    key = (database_key, old["id"], old["updated_at"])
                    with _history_metrics_lock:
                        _history_metrics_cache[key] = counts
                        _history_metrics_cache.move_to_end(key)
                        while (
                            len(_history_metrics_cache) > _HISTORY_METRICS_LIMIT
                        ):
                            _history_metrics_cache.popitem(last=False)
            result = []
            for row in rows:
                if row["history_stub"]:
                    message = self._message(row)
                    resources = visible_response_attachments(
                        [], message.pop("attachments", None)
                    )
                    if resources:
                        message["attachments"] = resources
                    message["historyStub"] = True
                    message["historyMetrics"] = metrics[row["id"]]
                    result.append(message)
                else:
                    result.append(full[row["id"]])
            return result

    def message_bodies(
        self, owner: str, conversation_id: str, ids: list[str]
    ) -> list[dict]:
        """Hydrate selected bodies, scoped to the owning conversation."""
        if not ids or len(ids) > 100:
            raise ValueError("Expected 1 to 100 message ids")
        with self.database.read_snapshot() as db:
            if not db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone():
                raise KeyError("Conversation not found")
            placeholders = ",".join("?" for _ in ids)
            rows = db.execute(
                f"SELECT * FROM messages WHERE conversation_id=? AND id IN ({placeholders}) "
                "ORDER BY created_at,id",
                [conversation_id, *ids],
            ).fetchall()
            return self._project_messages(db, owner, rows)

    def search_messages(
        self, owner: str, query: str, limit: int = 30
    ) -> list[dict]:
        return self.search_message_page(owner, query, limit=limit)["messages"]

    def search_message_page(
        self,
        owner: str,
        query: str,
        *,
        limit: int = 30,
        cursor: str | None = None,
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        previous = _cursor_decode(cursor)
        if not query.strip():
            return {"messages": [], "nextCursor": None}
        with self.database.read_snapshot() as db:
            params: list[Any] = [owner]
            if len(query) < 3 or not getattr(
                self.database, "fts_enabled", False
            ):
                sql = (
                    "SELECT m.*,c.title AS search_title FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                    r"WHERE c.owner=? AND m.text LIKE ? ESCAPE '\'"
                )
                params.append(_like_pattern(query))
            else:
                # MATCH can interpret operators; quote the literal search term.
                sql = (
                    "SELECT m.*,c.title AS search_title FROM message_search s JOIN messages m ON m.id=s.message_id "
                    "JOIN conversations c ON c.id=m.conversation_id "
                    "WHERE c.owner=? AND s.text MATCH ?"
                )
                params.append('"' + query.replace('"', '""') + '"')
            if previous is not None:
                sql += (
                    " AND (m.created_at < ? OR (m.created_at=? AND m.id < ?))"
                )
                params.extend([previous[0], previous[0], previous[1]])
            rows = db.execute(
                sql + " ORDER BY m.created_at DESC,m.id DESC LIMIT ?",
                [*params, limit + 1],
            ).fetchall()
            page = rows[:limit]
            messages = self._project_messages(db, owner, page)
            for message, row in zip(messages, page, strict=True):
                message["title"] = row["search_title"]
            return {
                "messages": messages,
                "nextCursor": _cursor_encode(
                    page[-1]["created_at"], page[-1]["id"]
                )
                if len(rows) > limit
                else None,
            }

    def create_project(
        self, owner: str, name: str, description: str = "", **metadata: Any
    ) -> dict:
        name = name.strip()[:160]
        if not name:
            raise ValueError("Project name is required")
        project_id = secrets.token_hex(12)
        now = _now()
        with self.database.connect() as db:
            db.execute(
                "INSERT INTO projects(id,owner,name,description,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    project_id,
                    owner,
                    name,
                    description[:4000],
                    _json(metadata),
                    now,
                    now,
                ),
            )
            return self._project(
                db.execute(
                    _PROJECT_ROWS + " WHERE p.owner=? AND p.id=?",
                    (owner, project_id),
                ).fetchone()
            )

    def project(self, owner: str, project_id: str) -> dict | None:
        with self.database.connect() as db:
            row = db.execute(
                _PROJECT_ROWS + " WHERE p.owner=? AND p.id=?",
                (owner, project_id),
            ).fetchone()
            return self._project(row) if row else None

    def projects(
        self,
        owner: str,
        *,
        limit: int = 30,
        search: str | None = None,
        cursor: str | None = None,
        sort_by: str = "updatedAt",
        sort_direction: str = "desc",
    ) -> dict:
        if sort_by not in _PROJECT_SORTS or sort_direction not in {
            "asc",
            "desc",
        }:
            raise ValueError("Invalid project sort")
        sort_key = _PROJECT_SORTS[sort_by]
        direction = sort_direction.upper()
        comparison = ">" if sort_direction == "asc" else "<"
        limit = max(1, min(int(limit), 100))
        filters = ["p.owner=?"]
        params: list[Any] = [owner]
        if search:
            filters.append(
                r"(p.name LIKE ? ESCAPE '\' OR p.description LIKE ? ESCAPE '\')"
            )
            params.extend([_like_pattern(search)] * 2)
        last = _workspace_cursor(cursor, sort_by, sort_direction)
        where = ""
        if last is not None:
            where = f" WHERE ({sort_key} {comparison} ? OR ({sort_key} = ? AND id {comparison} ?))"
            params.extend([last[0], last[0], last[1]])
        sql = (
            f"WITH projected AS ({_PROJECT_ROWS} WHERE "
            + " AND ".join(filters)
            + ") "
            f"SELECT *,{sort_key} AS _sort_key FROM projected"
            + where
            + f" ORDER BY {sort_key} {direction}, id {direction} LIMIT ?"
        )
        with self.database.read_snapshot() as db:
            rows = db.execute(sql, [*params, limit + 1]).fetchall()
        page = rows[:limit]
        return {
            "projects": [self._project(row) for row in page],
            "nextCursor": _encode_workspace_cursor(
                page[-1], sort_by, sort_direction
            )
            if len(rows) > limit
            else None,
        }

    def update_project(
        self, owner: str, project_id: str, payload: dict
    ) -> dict | None:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM projects WHERE owner=? AND id=?",
                (owner, project_id),
            ).fetchone()
            if not row:
                return None
            metadata = _decode(row["metadata"])
            metadata.update(
                {
                    key: value
                    for key, value in payload.items()
                    if key not in {"name", "description"}
                }
            )
            name = str(payload.get("name", row["name"])).strip()[:160]
            if not name:
                raise ValueError("Project name is required")
            db.execute(
                "UPDATE projects SET name=?,description=?,metadata=?,updated_at=? WHERE id=? AND owner=?",
                (
                    name,
                    str(payload.get("description", row["description"]))[:4000],
                    _json(metadata),
                    _now(),
                    project_id,
                    owner,
                ),
            )
            return self._project(
                db.execute(
                    _PROJECT_ROWS + " WHERE p.owner=? AND p.id=?",
                    (owner, project_id),
                ).fetchone()
            )

    def delete_project(self, owner: str, project_id: str) -> bool:
        with self.database.connect() as db:
            return (
                db.execute(
                    "DELETE FROM projects WHERE id=? AND owner=?",
                    (project_id, owner),
                ).rowcount
                > 0
            )

    def save_setting(self, owner: str, key: str, value: Any) -> None:
        with self.database.connect() as db:
            db.execute(
                "INSERT INTO settings(owner,key,value) VALUES(?,?,?) ON CONFLICT(owner,key) "
                "DO UPDATE SET value=excluded.value",
                (owner, key, _json(value)),
            )

    def merge_setting(
        self, owner: str, key: str, changes: dict, *, max_bytes: int
    ) -> dict:
        """Merge a preference patch without losing concurrent updates to other keys."""
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM settings WHERE owner=? AND key=?",
                (owner, key),
            ).fetchone()
            current = json.loads(row[0]) if row else {}
            merged = {
                **(current if isinstance(current, dict) else {}),
                **changes,
            }
            encoded = _json(merged)
            if len(encoded.encode("utf-8")) > max_bytes:
                raise ValueError("Preferences are too large")
            db.execute(
                "INSERT INTO settings(owner,key,value) VALUES(?,?,?) ON CONFLICT(owner,key) "
                "DO UPDATE SET value=excluded.value",
                (owner, key, encoded),
            )
            return merged

    def setting(self, owner: str, key: str, default: Any = None) -> Any:
        with self.database.connect() as db:
            row = db.execute(
                "SELECT value FROM settings WHERE owner=? AND key=?",
                (owner, key),
            ).fetchone()
            return json.loads(row[0]) if row else default
