"""Tests for Agent inherit-global machine permissions (#460)."""

import pytest

from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.tools.machine_permissions import (
    agent_access_policy,
    effective_machine_access,
    machine_access_context,
    machine_policy,
    resolve_agent_ceiling,
)
from workgate_control.oauth.core.scopes import SUPPORTED_OAUTH_SCOPE_SET

EXEC_A = "exec_aaaaaaaaaaaaaaaaaaaaaa"
EXEC_B = "exec_bbbbbbbbbbbbbbbbbbbbbb"


def test_agent_inherit_global_machine_permissions(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "chat")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("owner", {})["conversationId"]
    registered = (EXEC_A, EXEC_B)

    # Set global policy: EXEC_A=read, EXEC_B=none.
    machine_policy(
        "owner",
        repo=repo,
        registered=registered,
        changes={EXEC_A: "read", EXEC_B: "none"},
    )
    # Chat tries to widen EXEC_A=write, EXEC_B=write.
    machine_policy(
        "owner",
        repo=repo,
        registered=registered,
        conversation_id=cid,
        changes={EXEC_A: "write", EXEC_B: "write"},
    )

    agent = {
        "machine_default_permission": "inherit",
        "machine_permissions": {EXEC_B: "read"},
    }
    assert agent_access_policy(agent) == ({EXEC_B: "read"}, "inherit")

    ceiling, fallback = resolve_agent_ceiling(
        "owner",
        {EXEC_B: "read"},
        "inherit",
        repo=repo,
        registered=registered,
    )
    assert ceiling == {EXEC_A: "read", EXEC_B: "read"}
    assert fallback == "none"

    effective, default = effective_machine_access(
        "owner",
        cid,
        agent=agent,
        scopes=set(SUPPORTED_OAUTH_SCOPE_SET),
        repo=repo,
        registered=registered,
    )
    assert default == "inherit"
    # EXEC_A is capped by global 'read'; EXEC_B uses explicit agent override 'read'.
    assert effective == {EXEC_A: "read", EXEC_B: "read"}

    ctx = machine_access_context(
        "owner",
        cid,
        agent=agent,
        scopes=set(SUPPORTED_OAUTH_SCOPE_SET),
        repo=repo,
        registered=registered,
    )
    assert "inherit global machine permissions" in ctx

    with pytest.raises(ValueError, match="inherit"):
        agent_access_policy({"machine_default_permission": "invalid"})
