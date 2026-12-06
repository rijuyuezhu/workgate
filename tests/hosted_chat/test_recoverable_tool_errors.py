"""Tests for recoverable machine target errors and safe generation diagnostics (#482)."""

import json

import pytest

from workgate_chat.hosted_chat.error_diagnostics import generation_failure
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.tools.machine_permissions import (
    MachineTargetUnavailable,
    authorize_machine_action,
)

OWNER = "alice"
EXEC_ONLINE = "exec_aaaaaaaaaaaaaaaaaaaaaa"
EXEC_MISSING = "exec_bbbbbbbbbbbbbbbbbbbbbb"


def test_authorize_machine_action_raises_target_unavailable_for_invalid_or_missing(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path)
    repo = WorkspaceRepository(db)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO conversations(id,owner,title,metadata,created_at,updated_at) "
            "VALUES('c1',?,'t','{}',1,1)",
            (OWNER,),
        )

    with pytest.raises(
        MachineTargetUnavailable, match="Invalid target Executor"
    ):
        authorize_machine_action(
            OWNER,
            "c1",
            "not-an-executor",
            "read",
            agent=None,
            scopes={"shell:read"},
            repo=repo,
            registered=(EXEC_ONLINE,),
        )

    with pytest.raises(MachineTargetUnavailable, match="unavailable"):
        authorize_machine_action(
            OWNER,
            "c1",
            EXEC_MISSING,
            "read",
            agent=None,
            scopes={"shell:read"},
            repo=repo,
            registered=(EXEC_ONLINE,),
        )


def test_generation_failure_includes_explicit_cause_chain_without_leaking_secrets() -> (
    None
):
    class HttpError(RuntimeError):
        status_code = 502

    try:
        try:
            raise ValueError("secret-token-should-never-appear")
        except ValueError as inner:
            raise HttpError(
                "Web search is disabled for this conversation"
            ) from inner
    except HttpError as exc:
        payload = json.loads(generation_failure(exc, "run-123"))

    assert payload["type"] == "lsm_generation_error"
    assert "Web search is disabled for this conversation" in payload["message"]
    assert "HTTP status: 502" in payload["details"]
    assert "Caused by: ValueError" in payload["details"]
    assert "secret-token-should-never-appear" not in payload["details"]
    assert "secret-token-should-never-appear" not in payload["message"]

    # Plain un-raised exception without traceback or known safety reason.
    plain = json.loads(
        generation_failure(RuntimeError("raw-secret"), "run-456")
    )
    assert plain["message"] == "Generation failed (RuntimeError)"
    assert "raw-secret" not in plain["details"]
    assert "Caused by:" not in plain["details"]
