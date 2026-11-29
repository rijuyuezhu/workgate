"""Owner-scoped conversation bookmarks adapted from v6.0.3 tag_routes.py."""

import uuid

from .database import SQLiteDatabase
from .storage import WorkspaceRepository, _decode, _json, _now, _stamp


class BookmarkConflict(ValueError):
    pass


def _validate(payload: dict) -> tuple[str, str, int]:
    tag = payload.get("tag")
    description = payload.get("description", "")
    position = payload.get("position", 0)
    if not isinstance(tag, str) or not tag.strip() or len(tag) > 128:
        raise ValueError("Invalid bookmark name")
    if not isinstance(description, str) or len(description) > 1048:
        raise ValueError("Invalid bookmark description")
    if type(position) is not int or not 0 <= position <= 100_000:
        raise ValueError("Invalid bookmark position")
    return tag.strip(), description, position


def _record(row, count=0):
    return {
        "_id": row["id"],
        "user": row["owner"],
        "tag": row["tag"],
        "description": row["description"],
        "position": row["position"],
        "count": count,
        "createdAt": _stamp(row["created_at"] / 1_000_000),
        "updatedAt": _stamp(row["updated_at"] / 1_000_000),
    }


def _get(db, owner: str, tag: str):
    return db.execute(
        "SELECT * FROM webui_tags WHERE owner=? AND tag=?", (owner, tag)
    ).fetchone()


def _touch_references(db, owner: str, old: str, new: str | None):
    for row in db.execute(
        "SELECT id,metadata FROM conversations WHERE owner=? AND EXISTS "
        "(SELECT 1 FROM json_each(conversations.metadata,'$.tags') WHERE value=?)",
        (owner, old),
    ).fetchall():
        metadata = _decode(row["metadata"])
        tags = metadata.get("tags")
        if not isinstance(tags, list):
            continue
        metadata["tags"] = list(
            dict.fromkeys(
                new if value == old else value
                for value in tags
                if isinstance(value, str) and (value != old or new is not None)
            )
        )
        db.execute(
            "UPDATE conversations SET metadata=?,updated_at=? WHERE id=? AND owner=?",
            (_json(metadata), _now(), row["id"], owner),
        )


class Bookmarks:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    def list(self, owner: str) -> list[dict]:
        with self.database.read_snapshot() as db:
            rows = db.execute(
                "WITH counts AS (SELECT j.value AS tag,COUNT(DISTINCT c.id) AS count "
                "FROM conversations c,json_each(c.metadata,'$.tags') j "
                "WHERE c.owner=? AND j.type='text' GROUP BY j.value) "
                "SELECT t.*,coalesce(counts.count,0) AS count FROM webui_tags t "
                "LEFT JOIN counts ON counts.tag=t.tag WHERE t.owner=? "
                "ORDER BY t.position,t.created_at,t.id",
                (owner, owner),
            )
            return [_record(row, row["count"]) for row in rows]

    def create(self, owner: str, payload: dict) -> dict:
        tag, description, position = _validate(payload)
        attach = payload.get("addToConversation", False)
        if type(attach) is not bool:
            raise ValueError("Invalid bookmark assignment")
        cid = payload.get("conversationId")
        if attach and (not isinstance(cid, str) or not cid):
            raise ValueError("Invalid conversation id")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if _get(db, owner, tag) is not None:
                raise BookmarkConflict("Bookmark already exists")
            now = _now()
            db.execute(
                "INSERT INTO webui_tags(id,owner,tag,description,position,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()),
                    owner,
                    tag,
                    description,
                    position,
                    now,
                    now,
                ),
            )
            if attach:
                row = db.execute(
                    "SELECT metadata FROM conversations WHERE owner=? AND id=?",
                    (owner, cid),
                ).fetchone()
                if row is None:
                    raise KeyError("Conversation not found")
                if db.execute(
                    "SELECT 1 FROM active_subagent_threads WHERE thread_id=? AND owner=?",
                    (cid, owner),
                ).fetchone():
                    raise PermissionError("Child conversation is read-only")
                metadata = _decode(row["metadata"])
                existing = metadata.get("tags", [])
                tags = WorkspaceRepository._validate_tags(
                    db, owner, [*existing, tag]
                )
                metadata["tags"] = tags
                db.execute(
                    "UPDATE conversations SET metadata=?,updated_at=? WHERE id=? AND owner=?",
                    (_json(metadata), now, cid, owner),
                )
            return _record(_get(db, owner, tag))

    def update(self, owner: str, old: str, patch: dict) -> dict:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _get(db, owner, old)
            if row is None:
                raise KeyError("Bookmark not found")
            tag, description, position = _validate({**_record(row), **patch})
            if tag != old:
                if _get(db, owner, tag) is not None:
                    raise BookmarkConflict("Bookmark already exists")
                _touch_references(db, owner, old, tag)
            db.execute(
                "UPDATE webui_tags SET tag=?,description=?,position=?,updated_at=? WHERE owner=? AND id=?",
                (tag, description, position, _now(), owner, row["id"]),
            )
            return _record(_get(db, owner, tag))

    def delete(self, owner: str, tag: str) -> dict:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _get(db, owner, tag)
            if row is None:
                raise KeyError("Bookmark not found")
            _touch_references(db, owner, tag, None)
            db.execute(
                "DELETE FROM webui_tags WHERE owner=? AND id=?",
                (owner, row["id"]),
            )
            return _record(row)

    def assign(self, owner: str, cid: str, tags: object) -> list[str]:
        # Reuse the existing owner/child checks and atomic metadata update.
        result = WorkspaceRepository(self.database).update_conversation(
            owner, cid, {"tags": tags}
        )
        if result is None:
            raise KeyError("Conversation not found")
        return result["tags"]
