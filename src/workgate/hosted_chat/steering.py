"""LibreChat-steering wire contract and durable, owner-fenced SQLite queue.

Source: upstream v6.0.3 steering.py (dd91e6ff644257ab64ee8dc0a1ff112f0161e2b3),
packages/api/src/agents/steering/{request,runtime}.ts and
packages/api/src/stream/interfaces/IJobStore.ts. Every queue mutation is a
BEGIN IMMEDIATE transaction against the originating run; no browser-held
state or best-effort in-process queue can authorize a steer.
"""

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from .attachment_history import message_file_ids, resolve_message_files
from .content_filters import filters_from_snapshot, validate_message_submission
from .database import SQLiteDatabase
from .generation_actor_lease import ActorLease, ActorLeaseLost
from .generation_protocol import (
    EVENT_LIMIT,
    MAX_EVENT_BYTES,
    job_generation_protocol,
    public_content,
)
from .graph_member_scope import GraphMemberScope
from .storage import _json, _now

QUEUE_LIMIT = 10
RECEIPT_LIMIT = 100
RECEIPT_TTL_MS = 20 * 60 * 1000
MAX_TEXT_LENGTH = 16000
CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SteerRejection(Exception):
    def __init__(self, status: int, code: str, **fields):
        self.status = status
        self.body = {"code": code, **fields}
        super().__init__(code)


def _quotes(raw) -> list[str]:
    """Bound excerpts in the same structural shape as source quote normalization."""
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for value in raw:
        if isinstance(value, str) and value.strip():
            result.append(value.strip()[:1500])
            if len(result) == 10:
                break
    return result


def merged_text(item: dict) -> str:
    blocks = [
        "\n".join("> " + line for line in quote.split("\n"))
        for quote in item.get("quotes", [])
    ]
    text = item.get("text", item.get("steer", ""))
    return "\n\n".join([*blocks, text]) if blocks else text


def _public(item: dict) -> dict:
    return {
        key: item[key]
        for key in (
            "steerId",
            "clientSteerId",
            "text",
            "createdAt",
            "files",
            "quotes",
            "preempt",
            "preemptRevision",
        )
        if key in item
    }


def _fingerprint(
    text: str, files: list, preempt: bool, quotes: list[str]
) -> str:
    normalized = _json(
        {"text": text, "files": files, "preempt": preempt, "quotes": quotes}
    )
    return hashlib.sha256(normalized.encode()).hexdigest()


def reconcile_applied_steers(messages: list[dict], parts: list[dict]) -> bool:
    """Inject only undelivered durable parts in their original FIFO order."""
    seen = {
        message.get("steerId")
        for message in messages
        if message.get("source") == "steer"
    }
    added = False
    for part in parts:
        if part["steerId"] in seen:
            continue
        messages.append(
            {
                "role": "user",
                "content": merged_text(part),
                "source": "steer",
                "steerId": part["steerId"],
                "id": "steer:" + part["steerId"],
                "files": [
                    {"file_id": ident}
                    for ident in message_file_ids(part.get("files"))
                ],
            }
        )
        seen.add(part["steerId"])
        added = True
    return added


@dataclass
class SteeringStore:
    database: SQLiteDatabase

    @staticmethod
    def _append_event(db, run_id: str, event: dict) -> None:
        encoded = _json(event)
        if len(encoded.encode("utf-8")) > MAX_EVENT_BYTES:
            raise SteerRejection(413, "STEER_EVENT_TOO_LARGE")
        count = db.execute(
            "SELECT COUNT(*) FROM generation_events WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        if count >= EVENT_LIMIT:
            raise SteerRejection(429, "STEER_EVENT_LIMIT")
        db.execute(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            (run_id, encoded),
        )

    @staticmethod
    def _state(row) -> dict:
        return json.loads(row["state"])

    def _latest(self, db, owner: str, conversation_id: str):
        if db.execute(
            "SELECT 1 FROM active_subagent_threads WHERE owner=? AND thread_id=?",
            (owner, conversation_id),
        ).fetchone():
            raise SteerRejection(403, "CHILD_CONVERSATION_READ_ONLY")
        return db.execute(
            "SELECT r.* FROM runs r JOIN conversations c ON r.conversation_id=c.id "
            "WHERE c.owner=? AND c.id=? ORDER BY r.created_at DESC,r.id DESC LIMIT 1",
            (owner, conversation_id),
        ).fetchone()

    @staticmethod
    def _ensure_epoch(row, expected):
        if expected is None:
            return
        if type(expected) is not int or expected < 0:
            raise SteerRejection(400, "INVALID_GENERATION_IDENTITY")
        if (
            not row
            or json.loads(row["state"]).get("generationCreatedAt") != expected
        ):
            raise SteerRejection(409, "RUN_REPLACED")

    @staticmethod
    def _active_steers(state):
        return state.setdefault("steering", {"queue": [], "receipts": {}})

    def enqueue(
        self,
        owner: str,
        body: dict,
        *,
        preempt_capable: bool,
        validate_submission: Callable[[str], None] | None = None,
        expected_run_id: str | None = None,
    ) -> dict:
        cid = body.get("conversationId")
        if not isinstance(cid, str) or not cid or cid == "new":
            raise SteerRejection(400, "INVALID_CONVERSATION")
        raw_text = body.get("text")
        if (
            not isinstance(raw_text, str)
            or not raw_text.replace("\x00", "").strip()
        ):
            raise SteerRejection(400, "EMPTY_TEXT")
        text = raw_text.replace("\x00", "").strip()
        if len(text) > MAX_TEXT_LENGTH:
            raise SteerRejection(
                413, "STEER_TOO_LONG", maxLength=MAX_TEXT_LENGTH
            )
        client_id = body.get("clientSteerId")
        if client_id is not None and (
            not isinstance(client_id, str)
            or not CLIENT_ID_PATTERN.fullmatch(client_id)
        ):
            raise SteerRejection(400, "INVALID_CLIENT_STEER_ID")
        try:
            file_ids = message_file_ids(body.get("files"))
        except ValueError:
            raise SteerRejection(400, "INVALID_FILES") from None
        quotes = _quotes(body.get("quotes"))
        parts = [text, *quotes, merged_text({"text": text, "quotes": quotes})]
        if validate_submission is not None:
            for part in parts:
                validate_submission(part)
        desired_preempt = body.get("preempt") is True
        fingerprint = _fingerprint(text, file_ids, desired_preempt, quotes)
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._latest(db, owner, cid)
            filters = filters_from_snapshot(db, owner)
            for part in parts:
                validate_message_submission(part, filters)
            # Receipt must be read BEFORE current-run epoch fencing: a lost
            # ACK from a previous run must replay even if this chat moved on.
            if row is None:
                self._ensure_epoch(row, body.get("generationCreatedAt"))
                raise SteerRejection(404, "NO_ACTIVE_RUN")
            state = self._state(row)
            steer = self._active_steers(state)
            if client_id:
                # Replay includes terminal runs and survives a newly created run.
                past = db.execute(
                    "SELECT r.id,r.state FROM runs r WHERE r.conversation_id=? "
                    "ORDER BY r.created_at DESC,r.id DESC LIMIT 200",
                    (cid,),
                ).fetchall()
                for previous in past:
                    previous_state = json.loads(previous["state"])
                    receipt = (
                        (previous_state.get("steering") or {})
                        .get("receipts", {})
                        .get(client_id)
                    )
                    if receipt is None or (
                        receipt["state"] not in {"queued", "claimed"}
                        and receipt.get("expiresAt", 0)
                        <= int(time.time() * 1000)
                    ):
                        continue
                    if (
                        expected_run_id is not None
                        and previous["id"] != expected_run_id
                    ):
                        raise SteerRejection(409, "RUN_REPLACED")
                    if receipt["fingerprint"] != fingerprint:
                        raise SteerRejection(409, "STEER_IDEMPOTENCY_CONFLICT")
                    self._ensure_epoch(
                        previous, body.get("generationCreatedAt")
                    )
                    item = receipt["item"]
                    replay = self._ack(
                        cid, item, receipt["state"], receipt.get("position", 1)
                    )
                    replay["replayed"] = True
                    return replay
            self._ensure_epoch(row, body.get("generationCreatedAt"))
            if expected_run_id is not None and row["id"] != expected_run_id:
                raise SteerRejection(409, "RUN_REPLACED")
            if (
                file_ids
                and "nativeAdmission" in state
                and "shell:read" not in state["nativeAdmission"]["scopes"]
            ):
                raise PermissionError("Attachments require admitted read scope")
            if row["status"] not in {"running", "requires_action"}:
                raise SteerRejection(404, "NO_ACTIVE_RUN")
            if row["status"] == "requires_action":
                raise SteerRejection(409, "RUN_PAUSED")
            if len(steer["queue"]) >= QUEUE_LIMIT:
                raise SteerRejection(429, "STEER_QUEUE_FULL")
            # Applied/cancelled receipts expire after the upstream 20-minute
            # replay window; a queued item never loses its idempotency proof.
            now = int(time.time() * 1000)
            for receipt_id, receipt in list(steer["receipts"].items()):
                if (
                    receipt["state"] not in {"queued", "claimed"}
                    and receipt.get("expiresAt", 0) <= now
                ):
                    del steer["receipts"][receipt_id]
            if client_id and len(steer["receipts"]) >= RECEIPT_LIMIT:
                raise SteerRejection(429, "STEER_RECEIPT_LIMIT")
            try:
                files = resolve_message_files(db, owner, file_ids)
            except KeyError:
                raise SteerRejection(400, "INVALID_FILES") from None
            item = {
                "steerId": "steer_" + uuid.uuid4().hex,
                "text": text,
                "files": files,
                "quotes": quotes,
                "createdAt": now,
                "preempt": desired_preempt and preempt_capable,
                "preemptRevision": 1,
            }
            if client_id:
                item["clientSteerId"] = client_id
            steer["queue"].append(item)
            if client_id:
                steer["receipts"][client_id] = {
                    "item": item.copy(),
                    "fingerprint": fingerprint,
                    "position": len(steer["queue"]),
                    "state": "queued",
                    "expiresAt": now + RECEIPT_TTL_MS,
                }
            db.execute(
                "UPDATE runs SET state=?,updated_at=? WHERE id=?",
                (_json(state), _now(), row["id"]),
            )
            self._append_event(
                db,
                row["id"],
                {
                    "event": "on_steer_updated",
                    "data": {
                        "conversationId": cid,
                        "steers": [
                            {
                                k: item[k]
                                for k in (
                                    "steerId",
                                    "clientSteerId",
                                    "preempt",
                                    "preemptRevision",
                                )
                                if k in item
                            }
                        ],
                    },
                },
            )
            return self._ack(cid, item, "queued", len(steer["queue"]))

    @staticmethod
    def _ack(cid, item, state, position):
        return {
            "status": "queued",
            "steerId": item["steerId"],
            **(
                {"clientSteerId": item["clientSteerId"]}
                if item.get("clientSteerId")
                else {}
            ),
            "position": position,
            "conversationId": cid,
            "preempt": item["preempt"],
            "preemptRevision": item.get("preemptRevision", 0),
            "settled": state not in {"queued", "claimed"},
            "leftover": state == "leftover",
            **({"quotesAccepted": True} if item.get("quotes") else {}),
        }

    def mutate(
        self,
        owner,
        body,
        *,
        arm: bool,
        preempt_capable: bool,
        expected_run_id: str | None = None,
    ):
        cid = body.get("conversationId")
        sid = body.get("steerId")
        if not isinstance(cid, str) or not cid or cid == "new":
            raise SteerRejection(400, "INVALID_CONVERSATION")
        if not isinstance(sid, str) or not sid:
            raise SteerRejection(400, "INVALID_STEER_ID")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._latest(db, owner, cid)
            client_id = body.get("clientSteerId")
            if not arm and isinstance(client_id, str) and client_id:
                # Source cancel accepts a known leftover/cancelled receipt even
                # after a successor run has taken the conversation stream.
                prior = db.execute(
                    "SELECT r.* FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                    "WHERE c.owner=? AND c.id=? AND EXISTS ("
                    "SELECT 1 FROM json_each(r.state,'$.steering.receipts') receipt "
                    "WHERE receipt.key=? AND json_extract(receipt.value,'$.item.steerId')=?) "
                    "ORDER BY r.created_at DESC,r.id DESC LIMIT 1",
                    (owner, cid, client_id, sid),
                ).fetchall()
                for previous in prior:
                    previous_state = self._state(previous)
                    receipt = (
                        (previous_state.get("steering") or {})
                        .get("receipts", {})
                        .get(client_id)
                    )
                    if not receipt or receipt["item"]["steerId"] != sid:
                        continue
                    if (
                        expected_run_id is not None
                        and previous["id"] != expected_run_id
                    ):
                        raise SteerRejection(409, "RUN_REPLACED")
                    self._ensure_epoch(
                        previous, body.get("generationCreatedAt")
                    )
                    if receipt["state"] == "cancelled":
                        return {"removed": True, "replayed": True}
                    if receipt["state"] == "leftover":
                        receipt["state"] = "cancelled"
                        steers = previous_state.get("steering") or {}
                        steers["leftovers"] = [
                            item
                            for item in steers.get("leftovers", [])
                            if item.get("steerId") != sid
                        ]
                        db.execute(
                            "UPDATE runs SET state=?,updated_at=? WHERE id=?",
                            (_json(previous_state), _now(), previous["id"]),
                        )
                        return {"removed": True, "replayed": True}
                    break
            self._ensure_epoch(row, body.get("generationCreatedAt"))
            if row is None:
                return {"armed" if arm else "removed": False}
            if expected_run_id is not None and row["id"] != expected_run_id:
                raise SteerRejection(409, "RUN_REPLACED")
            state = self._state(row)
            steer = self._active_steers(state)
            result: dict = {"armed" if arm else "removed": False}
            if arm and (not preempt_capable or row["status"] != "running"):
                result["code"] = "PREEMPT_UNSUPPORTED"
                return result
            for index, item in enumerate(steer["queue"]):
                if item["steerId"] != sid:
                    continue
                receipt = steer["receipts"].get(item.get("clientSteerId"))
                if arm:
                    if item["preempt"]:
                        return result
                    item["preempt"] = True
                    item["preemptRevision"] += 1
                    if receipt:
                        receipt["item"] = item.copy()
                    result = {
                        "armed": True,
                        "preemptRevision": item["preemptRevision"],
                    }
                    self._append_event(
                        db,
                        row["id"],
                        {
                            "event": "on_steer_updated",
                            "data": {
                                "conversationId": cid,
                                "steers": [
                                    {
                                        k: item[k]
                                        for k in (
                                            "steerId",
                                            "clientSteerId",
                                            "preempt",
                                            "preemptRevision",
                                        )
                                        if k in item
                                    }
                                ],
                            },
                        },
                    )
                else:
                    steer["queue"].pop(index)
                    if receipt:
                        receipt["state"] = "cancelled"
                    result = {"removed": True}
                db.execute(
                    "UPDATE runs SET state=?,updated_at=? WHERE id=?",
                    (_json(state), _now(), row["id"]),
                )
                return result
            return result

    def has_preempt(self, owner, run_id):
        with self.database.connect() as db:
            row = db.execute(
                "SELECT state FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                "WHERE r.id=? AND c.owner=? AND r.status='running'",
                (run_id, owner),
            ).fetchone()
            return bool(
                row
                and any(
                    item.get("preempt")
                    for item in (self._state(row).get("steering") or {}).get(
                        "queue", []
                    )
                )
            )

    def drain(
        self,
        lease: ActorLease,
        *,
        boundary: str,
        scope: GraphMemberScope | None = None,
    ) -> list[dict]:
        """Consume FIFO and publish the exact public parts in one owned transaction."""
        if lease.database.path != self.database.path:
            raise ActorLeaseLost("Steering actor database mismatch")
        if boundary not in {"stream", "post_tools", "terminal"}:
            raise ValueError("Invalid steering boundary")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            lease.assert_current(db)
            if scope is not None:
                scope.resolve(db, lease)
            row = db.execute(
                "SELECT * FROM runs WHERE id=?", (lease.run_id,)
            ).fetchone()
            state = self._state(row)
            steer = self._active_steers(state)
            queue = steer["queue"]
            if not queue or (
                boundary == "stream"
                and not any(item["preempt"] for item in queue)
            ):
                return []
            index = len(
                public_content(
                    json.loads(event["data"])
                    for event in db.execute(
                        "SELECT data FROM generation_events WHERE run_id=? ORDER BY seq",
                        (lease.run_id,),
                    )
                )
            )
            applied = []
            for item in queue:
                receipt = steer["receipts"].get(item.get("clientSteerId"))
                if receipt is not None:
                    receipt["state"] = "applied"
                part = {
                    "type": "steer",
                    "steer": item["text"],
                    "steerId": item["steerId"],
                    **(
                        {"clientSteerId": item["clientSteerId"]}
                        if "clientSteerId" in item
                        else {}
                    ),
                    "createdAt": item["createdAt"],
                    "files": item["files"],
                    "quotes": item["quotes"],
                }
                applied.append(part)
                self._append_event(
                    db,
                    lease.run_id,
                    {
                        "event": "on_steer_applied",
                        "data": {
                            "steerId": item["steerId"],
                            **(
                                {"clientSteerId": item["clientSteerId"]}
                                if "clientSteerId" in item
                                else {}
                            ),
                            "index": index,
                            "part": part,
                            "responseMessageId": state["responseMessageId"],
                            "conversationId": row["conversation_id"],
                        },
                    },
                )
                index += 1
            state.setdefault("steerParts", []).extend(applied)
            # Routing is private recovery evidence, never part of the public event.
            routes = state.setdefault("steerDelivery", {})
            for part in applied:
                routes[part["steerId"]] = (
                    scope.checkpoint_namespace if scope is not None else ""
                )
            steer["queue"] = []
            db.execute(
                "UPDATE runs SET state=?,updated_at=? WHERE id=?",
                (_json(state), _now(), lease.run_id),
            )
            return applied

    def applied_parts(
        self, lease: ActorLease, *, scope: GraphMemberScope | None = None
    ) -> list[dict]:
        if lease.database.path != self.database.path:
            raise ActorLeaseLost("Steering actor database mismatch")
        with self.database.read_snapshot() as db:
            lease.assert_current(db)
            if scope is not None:
                scope.resolve(db, lease)
            row = db.execute(
                "SELECT state FROM runs WHERE id=?", (lease.run_id,)
            ).fetchone()
            state = self._state(row)
            routes = state.get("steerDelivery", {})
            namespace = scope.checkpoint_namespace if scope is not None else ""
            return [
                part
                for part in state.get("steerParts", [])
                if routes.get(part["steerId"], "") == namespace
            ]

    def pending(self, owner, run_id):
        return self.public_queue(owner, run_id)["pendingSteers"]

    def public_queue(self, owner, run_id):
        """Current queue and unreclaimed terminal receipts from one snapshot."""
        with self.database.connect() as db:
            row = db.execute(
                "SELECT r.state FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                "WHERE r.id=? AND c.owner=?",
                (run_id, owner),
            ).fetchone()
            steer = (self._state(row).get("steering") or {}) if row else {}
            return {
                "pendingSteers": [
                    _public(item) for item in steer.get("queue", [])
                ],
                "leftoverSteers": [
                    _public(item) for item in steer.get("leftovers", [])
                ],
            }

    def recoverable(
        self, owner: str, conversation_id: str, scopes: set[str]
    ) -> list[dict]:
        """Oldest live terminal receipts; only interactive, currently admitted runs."""
        result = []
        with self.database.read_snapshot() as db:
            rows = db.execute(
                "SELECT r.id,r.state FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                "WHERE c.owner=? AND c.id=? AND r.status NOT IN ('running','requires_action') "
                "AND json_type(r.state,'$.nativeAdmission')='object' "
                "AND json_extract(r.state,'$.detachedTaskId') IS NULL "
                "AND json_extract(r.state,'$.completionWakeupTaskId') IS NULL "
                "AND json_array_length(r.state,'$.steering.leftovers')>0 "
                "ORDER BY r.created_at,r.id",
                (owner, conversation_id),
            )
            for row in rows:
                state = self._state(row)
                admitted = state["nativeAdmission"].get("scopes")
                if not isinstance(admitted, list) or not set(admitted).issubset(
                    scopes
                ):
                    continue
                for item in state["steering"]["leftovers"]:
                    result.append(
                        {
                            **_public(item),
                            "runId": row["id"],
                            "generationCreatedAt": state["generationCreatedAt"],
                            "generationProtocolVersion": job_generation_protocol(
                                state
                            ),
                        }
                    )
                    if len(result) >= QUEUE_LIMIT * 2:
                        return result
        return result

    @staticmethod
    def settle_leftovers(state):
        steer = state.get("steering")
        if not steer:
            return []
        leftover = [_public(item) for item in steer["queue"]]
        for item in steer["queue"]:
            receipt = steer["receipts"].get(item.get("clientSteerId"))
            if receipt:
                receipt["state"] = "leftover"
        steer["queue"] = []
        if leftover:
            steer["leftovers"] = leftover
        return leftover
