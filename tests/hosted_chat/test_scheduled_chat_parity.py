"""Tests for scheduled chat tool permission parity under owner scope ceilings (#471)."""

import pytest
from tests.support.hosted_chat_http import provider, runtime_for

from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.control_host.schedule_host import (
    run_scheduled_generation,
)
from workgate_chat.hosted_chat.schedules.schedule_occurrences import (
    ScheduleOccurrences,
)
from workgate_chat.hosted_chat.schedules.schedules import ScheduleRepository

OWNER = "local-user"


@pytest.mark.asyncio
async def test_scheduled_chat_parity_with_owner_execution_scopes(
    tmp_path,
) -> None:
    runtime = runtime_for(tmp_path)
    database = provider(runtime)
    agent = AgentRepository(database).create(
        OWNER,
        {
            "name": "Scheduled Ops",
            "provider": "test-provider",
            "model": "test-model",
            "instructions": "Run checks",
        },
    )
    schedules = ScheduleRepository(database)

    # Reject unknown or duplicate executionScopes.
    with pytest.raises(ValueError, match="executionScopes"):
        schedules.create(
            OWNER,
            {
                "name": "Bad Scope",
                "prompt": "check",
                "agent_id": agent["id"],
                "cadence": {"frequency": "continuous", "delayMinutes": 10},
                "timezone": "UTC",
                "executionScopes": ["shell:admin"],
                "clientRequestId": "req-bad-1",
            },
        )
    with pytest.raises(ValueError, match="executionScopes"):
        schedules.create(
            OWNER,
            {
                "name": "Dup Scope",
                "prompt": "check",
                "agent_id": agent["id"],
                "cadence": {"frequency": "continuous", "delayMinutes": 10},
                "timezone": "UTC",
                "executionScopes": ["shell:read", "shell:read"],
                "clientRequestId": "req-bad-2",
            },
        )

    created = schedules.create(
        OWNER,
        {
            "name": "Scoped Check",
            "prompt": "inspect status",
            "agent_id": agent["id"],
            "cadence": {"frequency": "continuous", "delayMinutes": 10},
            "timezone": "UTC",
            "executionScopes": ["shell:read"],
            "clientRequestId": "req-scoped-1",
        },
    )
    assert created["executionScopes"] == ["shell:read"]

    occurrences = ScheduleOccurrences(database)
    claimed = occurrences.claim_due(
        owner=OWNER, schedule_id=created["id"], manual=True
    )
    assert len(claimed) == 1
    assert claimed[0].execution_scopes == ("shell:read",)

    pending = occurrences.pending()
    assert len(pending) == 1
    assert pending[0].execution_scopes == ("shell:read",)

    seen_tools: list[list[dict]] = []

    async def stream_tools(profile, messages, *, tools, **kwargs):
        seen_tools.append(list(tools))
        yield "scheduled check complete"

    ok = await run_scheduled_generation(
        runtime,
        database,
        claimed[0],
        stream_tools=stream_tools,
        stream_text=stream_tools,
    )
    assert ok is True
    assert seen_tools
    assert any(
        tool["function"]["name"] == "sleep"
        for batch in seen_tools
        for tool in batch
    )
