"""Tests for provider_errors (#503) and runtime wiring of diagnostics + memory retrieval."""

import json

import httpx

from workgate_chat.hosted_chat.control_host.foreground_loop import (
    safe_generation_error,
)
from workgate_chat.hosted_chat.error_diagnostics import generation_failure
from workgate_chat.hosted_chat.memory.memory import MemoryRepository
from workgate_chat.hosted_chat.providers.provider_errors import (
    ProviderStreamError,
    ResponsesStreamError,
    redact_provider_value,
    request_credentials,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.virtual_channels import cooldown_for


def test_provider_stream_error_classification_and_redaction() -> None:
    req = httpx.Request(
        "POST",
        "https://user:pass123@api.invalid/v1/responses?api_key=querysecret",
        headers={
            "Authorization": "Bearer super-secret-token",
            "Cookie": "sid=cookie-secret; theme=dark",
        },
    )
    resp = httpx.Response(200, request=req, headers={"x-request-id": "req-99"})
    creds = request_credentials(resp, credentials=("extra-secret",))
    assert "super-secret-token" in creds
    assert "cookie-secret" in creds
    assert "querysecret" in creds
    assert "pass123" in creds

    redacted = redact_provider_value(
        "Failed Bearer abc123 api_key=xyz sk-1234567890abcdef extra-secret\x1b[31m\nline2",
        credentials=("extra-secret",),
    )
    assert "abc123" not in redacted
    assert "sk-1234567890abcdef" not in redacted
    assert "extra-secret" not in redacted
    assert "\x1b" not in redacted

    transient = ResponsesStreamError.from_event(
        {
            "type": "response.failed",
            "response": {
                "error": {
                    "code": "rate_limit_exceeded",
                    "message": "Bearer super-secret-token rate limited",
                }
            },
        },
        response=resp,
    )
    assert transient.retryable is True
    assert transient.code == "rate_limit_exceeded"
    assert transient.fields["request_id"] == "req-99"
    assert "super-secret-token" not in transient.fields["message"]
    assert cooldown_for(transient) == 10.0
    assert "rate_limit_exceeded" in safe_generation_error(transient)

    permanent = ProviderStreamError.from_event(
        {"error": {"code": "invalid_api_key", "message": "bad key"}},
    )
    assert permanent.retryable is False
    assert cooldown_for(permanent) == 300.0

    bad_req = ProviderStreamError("error", code="400")
    assert bad_req.retryable is False
    assert cooldown_for(bad_req) is None

    diag = json.loads(generation_failure(transient, "run-1"))
    assert "Provider code: rate_limit_exceeded" in diag["details"]
    assert "Provider request_id: req-99" in diag["details"]


def test_memory_provider_context_prioritizes_lexical_query_matches(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path)
    repo = WorkspaceRepository(db)
    repo.save_setting(
        "alice",
        "webui.memory.config",
        {"disabled": False, "validKeys": ["pref", "stack", "unrelated"]},
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO conversations(id,owner,title,metadata,created_at,updated_at) "
            "VALUES('c1','alice','t','{}',1,1)"
        )
    mem = MemoryRepository(db)
    mem.write("alice", "pref", "User prefers Rust and Cargo for CLI tools")
    mem.write("alice", "unrelated", "User likes green tea in the afternoon")

    ctx = mem.provider_context(
        "alice", "c1", None, query="help with Rust Cargo"
    )
    assert ctx is not None
    assert "Rust and Cargo" in ctx
    assert "green tea" in ctx
    assert ctx.index("green tea") < ctx.index("Rust and Cargo")
