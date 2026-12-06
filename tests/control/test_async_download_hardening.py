"""Regression tests for download cache privacy (#521) and live task completion (#522)."""

import asyncio

import pytest

from workgate_chat.hosted_chat.control_host import (
    session_tools as hosted_chat_session_tools,
)


@pytest.mark.asyncio
async def test_await_authorized_returns_task_completed_during_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hosted_chat_session_tools, "_AUTHORIZATION_RECHECK_SECONDS", 0.01
    )
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    checks = 0

    def check_auth() -> None:
        nonlocal checks
        checks += 1
        if not future.done():
            future.set_result("completed-during-recheck")

    result = await hosted_chat_session_tools._await_authorized(
        future, check_auth
    )
    assert result == "completed-during-recheck"
    assert checks == 1


@pytest.mark.asyncio
async def test_await_authorized_still_enforces_revocation_before_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hosted_chat_session_tools, "_AUTHORIZATION_RECHECK_SECONDS", 0.01
    )
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    future.set_result("secret")

    def revoked() -> None:
        raise PermissionError("revoked")

    with pytest.raises(PermissionError, match="revoked"):
        await hosted_chat_session_tools._await_authorized(future, revoked)
