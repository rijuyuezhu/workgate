"""Tests for cancellable sleep tool (#448) and live project/conversation metadata (#466)."""

import asyncio
import json

import pytest

from workgate_chat.hosted_chat.approvals.approval_settings import is_dangerous
from workgate_chat.hosted_chat.tools.sleep_tool import (
    SLEEP_TOOL_NAME,
    SLEEP_TOOLS,
    invoke_sleep,
    sleep_seconds,
)


def test_sleep_seconds_validation_and_approval_safety() -> None:
    assert SLEEP_TOOLS[0]["function"]["name"] == SLEEP_TOOL_NAME
    assert is_dangerous("sleep", {"seconds": 10}) is False
    assert sleep_seconds({}) == 10.0
    assert sleep_seconds({"seconds": 0}) == 0.0
    assert sleep_seconds({"seconds": 300}) == 300.0
    for bad in (
        {"seconds": -1},
        {"seconds": 301},
        {"seconds": True},
        {"seconds": "10"},
        {"seconds": 1, "extra": 2},
    ):
        with pytest.raises(ValueError, match="between 0 and 300"):
            sleep_seconds(bad)


@pytest.mark.asyncio
async def test_invoke_sleep_completes_rechecks_grant_and_cancels() -> None:
    checks = 0

    def check_grant() -> None:
        nonlocal checks
        checks += 1

    payload = json.loads(await invoke_sleep(0.01, check_grant))
    assert payload["slept_seconds"] >= 0.0
    assert checks >= 2

    def revoked() -> None:
        raise PermissionError("grant revoked")

    with pytest.raises(PermissionError, match="grant revoked"):
        await invoke_sleep(0.05, revoked)

    task = asyncio.create_task(invoke_sleep(60.0, check_grant))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
