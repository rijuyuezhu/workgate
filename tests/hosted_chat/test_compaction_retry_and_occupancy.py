"""Tests for compaction summary retries, blocking CompactionFailed (#472), 85% default trigger (#449), and channel occupancy (#484)."""

from types import SimpleNamespace

import pytest

from workgate_chat.hosted_chat.agents import agent_runtime
from workgate_chat.hosted_chat.context.compaction import CompactionFailed
from workgate_chat.hosted_chat.context.context_budget import (
    DEFAULT_COMPACTION_RATIO,
    SummaryRequestLimits,
    should_trigger_summarization,
)
from workgate_chat.hosted_chat.control_host import (
    compaction as hosted_chat_compaction,
)
from workgate_chat.hosted_chat.control_host.compaction import (
    ForegroundCompaction,
    _SummaryResponseError,
)
from workgate_chat.hosted_chat.providers.provider_common import ModelFinish


class _StubNode:
    def __init__(self) -> None:
        self.checkpoint = SimpleNamespace(
            lease=SimpleNamespace(
                owner="owner",
                detached_task_id=None,
                wakeup_task_id=None,
            ),
            scope=None,
        )

    async def refresh_tools(self, _state: object) -> None:
        return None

    def project_messages(self, _state: object) -> list[dict]:
        return []

    def validate_model_input(
        self, _state: object, _messages: list[dict]
    ) -> None:
        return None

    def current_grant(self) -> None:
        return None


def test_default_compaction_ratio_triggers_at_85_percent() -> None:
    assert DEFAULT_COMPACTION_RATIO == 0.85
    trigger = {"type": "token_ratio", "value": DEFAULT_COMPACTION_RATIO}
    assert not should_trigger_summarization(
        messages_to_refine_count=4,
        trigger=trigger,
        max_context_tokens=1000,
        pre_prune_context_tokens=800,
        remaining_context_tokens=200,
    )
    assert should_trigger_summarization(
        messages_to_refine_count=4,
        trigger=trigger,
        max_context_tokens=1000,
        pre_prune_context_tokens=850,
        remaining_context_tokens=150,
    )


@pytest.mark.asyncio
async def test_request_summary_retries_transient_empty_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_runtime, "_MODEL_RETRY_DELAYS", (0.01, 0.01))
    attempts = 0

    async def fake_stream(
        _profile, _messages, *, max_tokens: int, emit_finish_reason: bool
    ):
        nonlocal attempts
        del max_tokens, emit_finish_reason
        attempts += 1
        if attempts == 1:
            yield ""
            yield ModelFinish("openai", "stop")
            return
        yield "Compact summary of prior work."
        yield ModelFinish("openai", "stop")

    compaction = ForegroundCompaction(
        _StubNode(),  # type: ignore[arg-type]
        fake_stream,
        preempt=lambda: False,
    )
    summary = await compaction._request_summary(
        SimpleNamespace(provider="openai", model="gpt-5"),
        [{"role": "user", "content": "summarize"}],
        SummaryRequestLimits(None, output_limit=256),
    )
    assert summary == "Compact summary of prior work."
    assert attempts == 2


@pytest.mark.asyncio
async def test_before_model_blocks_generation_with_compaction_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compaction = ForegroundCompaction(
        _StubNode(),  # type: ignore[arg-type]
        lambda *_args, **_kwargs: None,
        preempt=lambda: False,
    )

    async def fail_compact(_state: object) -> None:
        raise _SummaryResponseError("empty")

    monkeypatch.setattr(compaction, "_compact", fail_compact)

    with pytest.raises(CompactionFailed, match="Original history is preserved"):
        await compaction.before_model(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_before_model_preserves_safety_and_preemption_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compaction = ForegroundCompaction(
        _StubNode(),  # type: ignore[arg-type]
        lambda *_args, **_kwargs: None,
        preempt=lambda: False,
    )

    async def safety_fail(_state: object) -> None:
        raise agent_runtime.RuntimeSafetyError("blocked")

    monkeypatch.setattr(compaction, "_compact", safety_fail)
    with pytest.raises(agent_runtime.RuntimeSafetyError):
        await compaction.before_model(object())  # type: ignore[arg-type]

    async def preempt_fail(_state: object) -> None:
        raise InterruptedError("preempted")

    monkeypatch.setattr(compaction, "_compact", preempt_fail)
    with pytest.raises(InterruptedError):
        await compaction.before_model(object())  # type: ignore[arg-type]
    assert hosted_chat_compaction._TRUNCATED
