"""Regression tests for compaction status recovery (#541, #544)."""

from starlette.testclient import TestClient
from tests.support.paired import build_paired_control_harness

from workgate_chat.hosted_chat import http as hosted_chat
from workgate_chat.hosted_chat.generations.generation_actor_lease import (
    ActorLease,
)
from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_control.control.http.app import build_http_app
from workgate_core.config.settings import clear_settings_cache, get_settings


def _store(tmp_path) -> tuple[SQLiteDatabase, GenerationStore]:
    db = SQLiteDatabase(tmp_path)
    return db, GenerationStore(db)


def test_active_compaction_and_manual_compaction_result(tmp_path):
    db, store = _store(tmp_path)
    first, _ = store.begin("alice", {"text": "hello"})
    lease = ActorLease.claim(db, "alice", first.run_id)
    assert lease is not None
    assert store.active_compaction("alice", first.conversation_id) == {
        "active": False
    }

    receipt = store.request_live_compaction("alice", first.conversation_id)
    assert store.active_compaction("alice", first.conversation_id) == {
        "active": True,
        "receipt": receipt,
    }
    assert store.finish(
        "alice", first.run_id, status="complete", text="hi", actor_lease=lease
    )
    assert store.active_compaction("alice", first.conversation_id) == {
        "active": False
    }

    manual, _ = store.begin(
        "alice",
        {
            "conversationId": first.conversation_id,
            "parentMessageId": first.response_message_id,
            "compact": True,
            "text": "",
        },
    )
    assert store.active_compaction("alice", first.conversation_id) == {
        "active": True,
        "receipt": {"runId": manual.run_id, "requestId": "manual"},
    }
    assert store.compaction_result("alice", manual.run_id, "manual") == {
        "status": "pending"
    }

    manual_lease = ActorLease.claim(db, "alice", manual.run_id)
    assert manual_lease is not None
    with db.connect() as conn:
        conn.execute(
            'UPDATE runs SET state=json_set(state, \'$.compaction\', json(\'{"fingerprint":"fp","scope":"manual","boundary":1,"summary":"Compacted summary.","tokenCount":12}\')) WHERE id=?',
            (manual.run_id,),
        )
    assert store.finish(
        "alice",
        manual.run_id,
        status="complete",
        text="Compacted summary.",
        actor_lease=manual_lease,
    )
    assert store.active_compaction("alice", first.conversation_id) == {
        "active": False
    }
    result = store.compaction_result("alice", manual.run_id, "manual")
    assert result["status"] == "complete"
    assert result["responseMessageId"] == manual.response_message_id
    assert result["generationCreatedAt"] == manual.generation_created_at
    assert result["responseMessage"]["messageId"] == manual.response_message_id


def test_http_compact_recovery_and_manual_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("WORKGATE_AGENT_BRIDGE_ENABLED", "false")
    monkeypatch.setenv("WORKGATE_AUTH_MODE", "none")
    clear_settings_cache()
    try:
        harness = build_paired_control_harness(get_settings())
        runtime = harness.control
        db = SQLiteDatabase(runtime.config.state_dir)
        store = GenerationStore(db)
        first, _ = store.begin("local-user", {"text": "initial turn"})
        lease = ActorLease.claim(db, "local-user", first.run_id)
        assert lease is not None
        assert store.finish(
            "local-user",
            first.run_id,
            status="complete",
            text="initial reply",
            actor_lease=lease,
        )

        launched: list[str] = []

        async def fake_run(
            _runtime, database, owner, run_id, **_kwargs
        ) -> None:
            launched.append(run_id)
            run_lease = ActorLease.claim(database, owner, run_id)
            assert run_lease is not None
            with database.connect() as conn:
                conn.execute(
                    'UPDATE runs SET state=json_set(state, \'$.compaction\', json(\'{"fingerprint":"fp","scope":"manual","boundary":1,"summary":"Compacted summary.","tokenCount":12}\')) WHERE id=?',
                    (run_id,),
                )
            GenerationStore(database).finish(
                owner,
                run_id,
                status="complete",
                text="Manual checkpoint.",
                actor_lease=run_lease,
            )

        monkeypatch.setattr(
            hosted_chat, "run_authenticated_generation", fake_run
        )

        with TestClient(build_http_app(runtime=runtime)) as client:
            bad = client.get("/api/ui/chat/generations/compact")
            assert bad.status_code == 400

            idle = client.get(
                f"/api/ui/chat/generations/compact?conversationId={first.conversation_id}"
            )
            assert idle.status_code == 200
            assert idle.json() == {"active": False}

            admitted = client.post(
                "/api/ui/chat/generations/compact",
                json={
                    "conversationId": first.conversation_id,
                    "parentMessageId": first.response_message_id,
                    "clientRequestId": "req-1",
                },
            )
            assert admitted.status_code == 202, admitted.text
            receipt = admitted.json()
            assert receipt["requestId"] == "manual"
            run_id = receipt["runId"]

            # Wait for background task to finish via TestClient event loop.
            status = client.get(
                f"/api/ui/chat/generations/compact/{run_id}/manual"
            )
            assert status.status_code == 200
            body = status.json()
            assert body["status"] in {"pending", "complete"}
            if body["status"] == "complete":
                assert "responseMessageId" in body
                assert "responseMessage" in body
    finally:
        clear_settings_cache()
