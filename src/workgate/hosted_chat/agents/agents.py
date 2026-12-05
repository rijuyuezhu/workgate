"""LibreChat-compatible agent authoring and revision tracking in SQLite.

Source: upstream v6.0.3, webui/agents.py
(78384395bf93b00642c6a45fb7d7bbb7a3c01446). See LICENSE.upstream.
Owner-scoped authoring in the existing private Workgate SQLite database.
"""

import json
import secrets
from typing import Any

from ..content_filters import filters_from_snapshot, validate_agent_submission
from ..graph.graph_topology import build_graph_topology, graph_members
from ..skills.skill_selection import validate_skill_selection
from ..storage.database import SQLiteDatabase
from ..storage.storage import (
    _cursor_decode,
    _cursor_encode,
    _like_pattern,
    _now,
)
from .agent_validation import (
    clean_agent_config,
    replace_graph_self,
    sanitize_model_parameters,
)


def _json(value: dict) -> str:
    # SQLite's JSON queries require actual JSON, not Python NaN/Infinity.
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _normalize_model_config(config: dict) -> dict:
    """Move legacy web_search out of model_parameters and strip retired transport controls (#441)."""
    params = config.get("model_parameters")
    if isinstance(params, dict):
        if (
            "web_search" not in config
            and type(params.get("web_search")) is bool
        ):
            config["web_search"] = params["web_search"]
        for key in (
            "web_search",
            "useResponsesApi",
            "url_context",
            "resendFiles",
            "imageDetail",
            "fileTokenLimit",
            "disableStreaming",
            "region",
        ):
            params.pop(key, None)
    return config


class AgentRepository:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    @staticmethod
    def _from_row(row: Any) -> dict:
        value = _normalize_model_config(json.loads(row["config"]))
        value.setdefault("web_search", True)
        value.update(
            {
                "id": row["id"],
                "_id": row["id"],
                "author": row["owner"],
                "name": row["name"],
                "description": row["description"],
                "created_at": int(row["created_at"] / 1_000_000),
                "createdAt": int(row["created_at"] / 1_000_000),
                "updatedAt": int(row["updated_at"] / 1_000_000),
                "version": int(value.get("_version", 1)),
                "isEditable": True,
            }
        )
        value.pop("_version", None)
        return value

    @staticmethod
    def _validate_graph(db, owner: str, agent_id: str, config: dict) -> None:
        graph = {**config, "id": agent_id}
        members = graph_members(graph)
        references = set(members)
        subagents = config.get("subagents", {})
        if subagents.get("enabled") is True:
            references.update(subagents.get("agent_ids", []))
            for team in subagents.get("graphs", []):
                references.update(team["agent_ids"])
        for ident in sorted(references):
            if ident == agent_id:
                continue
            row = db.execute(
                "SELECT owner FROM agents WHERE id=?", (ident,)
            ).fetchone()
            if row is None:
                raise ValueError("Referenced Agent does not exist")
            if row["owner"] != owner:
                raise PermissionError("Referenced Agent is not accessible")
        if (
            config.get("edges")
            or config.get("entryAgentId") is not None
            or config.get("resultAgentId") is not None
        ):
            build_graph_topology(graph, members)

    @staticmethod
    def _validate_resources(db, owner: str, config: dict) -> None:
        validate_skill_selection(db, owner, config)
        # Validate live references in the same write transaction as every
        # revision, including clones and restores. A prepared deletion owns
        # the file until its journal is reconciled.
        for identity in (
            config.get("tool_resources", {})
            .get("context", {})
            .get("file_ids", [])
        ):
            row = db.execute(
                "SELECT 1 FROM attachments WHERE id=? AND owner=? "
                "AND NOT EXISTS (SELECT 1 FROM attachment_deletions WHERE file_id=?)",
                (identity, owner, identity),
            ).fetchone()
            if row is None:
                raise ValueError("Context attachment is not available")

    def create(self, owner: str, body: dict) -> dict:
        return self._create(owner, clean_agent_config(body, create=True))

    def _create(
        self, owner: str, values: dict, *, clone_from: str | None = None
    ) -> dict:
        agent_id = "agent_" + secrets.token_hex(12)
        now = _now()
        values = replace_graph_self(values, "", agent_id)
        if clone_from is not None:
            values = replace_graph_self(values, clone_from, agent_id)
        values = _normalize_model_config(values)
        values.setdefault("model_parameters", {})
        values.setdefault("web_search", True)
        values.setdefault("conversation_starters", [])
        values.setdefault("category", "general")
        values["category"] = values["category"].strip()
        values["model_parameters"] = sanitize_model_parameters(
            values["model_parameters"]
        )
        values["_version"] = 1
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            validate_agent_submission(values, filters_from_snapshot(db, owner))
            self._validate_graph(db, owner, agent_id, values)
            self._validate_resources(db, owner, values)
            db.execute(
                "INSERT INTO agents(id,owner,name,description,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    agent_id,
                    owner,
                    str(values.get("name") or ""),
                    str(values.get("description") or ""),
                    _json(values),
                    now,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO agent_versions(agent_id,version,snapshot,created_at) VALUES(?,?,?,?)",
                (agent_id, 1, _json(values), now),
            )
            return self._from_row(
                db.execute(
                    "SELECT * FROM agents WHERE id=?", (agent_id,)
                ).fetchone()
            )

    def get(self, owner: str, agent_id: str) -> dict | None:
        with self.database.connect() as db:
            row = db.execute(
                "SELECT * FROM agents WHERE owner=? AND id=?", (owner, agent_id)
            ).fetchone()
            return self._from_row(row) if row else None

    def list(
        self,
        owner: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
        category: str | None = None,
        search: str | None = None,
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        filters = ["owner=?"]
        params: list[Any] = [owner]
        if category:
            filters.append("json_extract(config,'$.category')=?")
            params.append(category)
        if search:
            filters.append(
                "(name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')"
            )
            params.extend([_like_pattern(search)] * 2)
        if cursor:
            decoded = _cursor_decode(cursor)
            assert decoded is not None
            stamp, ident = decoded
            filters.append("(updated_at<? OR (updated_at=? AND id<?))")
            params.extend([stamp, stamp, ident])
        with self.database.connect() as db:
            rows = db.execute(
                "SELECT * FROM agents WHERE "
                + " AND ".join(filters)
                + " ORDER BY updated_at DESC,id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
        values = [self._from_row(row) for row in rows[:limit]]
        has_more = len(rows) > limit
        return {
            "object": "list",
            "data": values,
            "first_id": values[0]["id"] if values else "",
            "last_id": values[-1]["id"] if values else "",
            "has_more": has_more,
            **(
                {
                    "after": _cursor_encode(
                        rows[limit - 1]["updated_at"], rows[limit - 1]["id"]
                    )
                }
                if has_more
                else {}
            ),
        }

    def update(self, owner: str, agent_id: str, changes: dict) -> dict | None:
        values = clean_agent_config(changes)
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._update_locked(db, owner, agent_id, values)

    def _update_locked(
        self,
        db: Any,
        owner: str,
        agent_id: str,
        values: dict,
        *,
        restore: bool = False,
    ) -> dict | None:
        """Apply one validated revision inside the caller's SQLite transaction."""
        row = db.execute(
            "SELECT * FROM agents WHERE owner=? AND id=?", (owner, agent_id)
        ).fetchone()
        if row is None:
            return None
        values = replace_graph_self(values, "", agent_id)
        if "model_parameters" in values:
            values["model_parameters"] = sanitize_model_parameters(
                values["model_parameters"]
            )
        if "category" in values:
            values["category"] = values["category"].strip()
        values = _normalize_model_config(values)
        config = _normalize_model_config(json.loads(row["config"]))
        if restore:
            previous_version = int(config.get("_version", 1))
            config = {**values, "_version": previous_version}
        else:
            config.update(values)
        if restore or set(values) & {
            "edges",
            "graphAgentIds",
            "entryAgentId",
            "resultAgentId",
            "maxHandoffs",
            "subagents",
        }:
            self._validate_graph(db, owner, agent_id, config)
        self._validate_resources(db, owner, config)
        validate_agent_submission(config, filters_from_snapshot(db, owner))
        version = int(config.get("_version", 1)) + 1
        config["_version"] = version
        now = _now()
        db.execute(
            "UPDATE agents SET name=?,description=?,config=?,updated_at=? WHERE id=? AND owner=?",
            (
                str(config.get("name") or ""),
                str(config.get("description") or ""),
                _json(config),
                now,
                agent_id,
                owner,
            ),
        )
        db.execute(
            "INSERT INTO agent_versions(agent_id,version,snapshot,created_at) VALUES(?,?,?,?)",
            (agent_id, version, _json(config), now),
        )
        return self._from_row(
            db.execute(
                "SELECT * FROM agents WHERE id=?", (agent_id,)
            ).fetchone()
        )

    def add_resource_file(
        self,
        owner: str,
        agent_id: str,
        resource: str,
        file_id: str,
        *,
        db: Any = None,
    ) -> dict:
        """Adapt the upstream add-to-set operator to native Agent revisions."""
        if resource != "context" or not isinstance(file_id, str) or not file_id:
            raise ValueError("Invalid context resource")
        if db is None:
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self.add_resource_file(
                    owner, agent_id, resource, file_id, db=connection
                )
        if not db.in_transaction:
            raise ValueError("Resource binding requires an active transaction")
        row = db.execute(
            "SELECT * FROM agents WHERE id=? AND owner=?", (agent_id, owner)
        ).fetchone()
        if row is None:
            raise KeyError("Agent not found")
        config = json.loads(row["config"])
        resources = config.setdefault("tool_resources", {})
        ids = resources.setdefault("context", {}).setdefault("file_ids", [])
        if file_id not in ids:
            ids.append(file_id)
        tools = config.setdefault("tools", [])
        if "context" not in tools:
            tools.append("context")
        values = clean_agent_config(
            {"tools": tools, "tool_resources": resources}
        )
        updated = self._update_locked(db, owner, agent_id, values)
        assert updated is not None
        return updated

    def remove_resource_files(
        self, owner: str, agent_id: str, files: list[dict], *, db: Any = None
    ) -> dict:
        """Detach shared references, preserving bytes and fencing stale runs."""
        if not isinstance(files, list) or len(files) > 100:
            raise ValueError("Invalid context resource file list")
        removed = set()
        for value in files:
            if (
                not isinstance(value, dict)
                or set(value) != {"tool_resource", "file_id"}
                or value["tool_resource"] != "context"
                or not isinstance(value["file_id"], str)
                or not value["file_id"]
                or len(value["file_id"]) > 128
            ):
                raise ValueError("Invalid context resource file")
            removed.add(value["file_id"])
        if db is None:
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self.remove_resource_files(
                    owner, agent_id, files, db=connection
                )
        if not db.in_transaction:
            raise ValueError("Resource binding requires an active transaction")
        row = db.execute(
            "SELECT * FROM agents WHERE id=? AND owner=?", (agent_id, owner)
        ).fetchone()
        if row is None:
            raise KeyError("Agent not found")
        config = json.loads(row["config"])
        resources = config.get("tool_resources", {})
        context = resources.get("context", {})
        ids = context.get("file_ids", [])
        remaining = [identity for identity in ids if identity not in removed]
        if remaining == ids:
            return self._from_row(row)
        context["file_ids"] = remaining
        # Unlike the upstream unversioned pull, the native admitted Agent
        # revision is an execution fence: detaching must invalidate it.
        values = clean_agent_config({"tool_resources": resources})
        updated = self._update_locked(db, owner, agent_id, values)
        assert updated is not None
        return updated

    def versions(self, owner: str, agent_id: str) -> list[dict] | None:
        with self.database.read_snapshot() as db:
            row = db.execute(
                "SELECT 1 FROM agents WHERE owner=? AND id=?", (owner, agent_id)
            ).fetchone()
            if row is None:
                return None
            versions = db.execute(
                "SELECT snapshot FROM agent_versions WHERE agent_id=? ORDER BY version DESC",
                (agent_id,),
            ).fetchall()
        snapshots = []
        for version in versions:
            payload = _normalize_model_config(json.loads(version[0]))
            payload.setdefault("web_search", True)
            payload["id"] = agent_id
            payload["version"] = payload.pop("_version", 1)
            snapshots.append(payload)
        return snapshots

    def revert(
        self,
        owner: str,
        agent_id: str,
        version_index: int | None = None,
        *,
        version: int | None = None,
    ) -> dict | None:
        if (
            (version_index is None) == (version is None)
            or (
                version is not None
                and (type(version) is not int or not 1 <= version <= 2**63 - 1)
            )
            or (
                version_index is not None
                and (
                    type(version_index) is not int
                    or not 0 <= version_index <= 2**63 - 1
                )
            )
        ):
            raise ValueError("Unknown agent version")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM agents WHERE owner=? AND id=?", (owner, agent_id)
            ).fetchone():
                return None
            if version is not None:
                row = db.execute(
                    "SELECT snapshot FROM agent_versions WHERE agent_id=? AND version=?",
                    (agent_id, version),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT snapshot FROM agent_versions WHERE agent_id=? ORDER BY version DESC LIMIT 1 OFFSET ?",
                    (agent_id, version_index),
                ).fetchone()
            if row is None:
                raise ValueError("Unknown agent version")
            values = clean_agent_config(
                json.loads(row["snapshot"]), create=True
            )
            return self._update_locked(
                db, owner, agent_id, values, restore=True
            )

    def delete(self, owner: str, agent_id: str) -> bool:
        with self.database.connect() as db:
            return (
                db.execute(
                    "DELETE FROM agents WHERE id=? AND owner=?",
                    (agent_id, owner),
                ).rowcount
                > 0
            )

    def duplicate(self, owner: str, agent_id: str) -> dict | None:
        current = self.get(owner, agent_id)
        if current is None:
            return None
        values = clean_agent_config(current, create=True)
        values["name"] = (values.get("name") or "Agent") + " (copy)"
        duplicate = self._create(owner, values, clone_from=agent_id)
        return {"agent": duplicate, "actions": []}
