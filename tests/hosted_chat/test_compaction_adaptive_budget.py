"""Regression tests for adaptive compaction budgeting, calibration, and capacity errors (#527, #544, 4cf9c1b4, 22b9fd60)."""

import json
from types import SimpleNamespace

import httpx
import pytest

from workgate_chat.hosted_chat.context.compaction import (
    SummaryResponseError,
    rejected_summary_context_usage,
    rejected_summary_output_limit,
    resolve_checkpoint_message,
    strip_unusable_summary_parts,
    summary_capacity_error,
    summary_context_rejected,
)
from workgate_chat.hosted_chat.context.context_budget import (
    SummaryRequestLimits,
    calculate_budget,
    context_usage_snapshot,
    message_token_count,
    summary_generation_budget,
)
from workgate_chat.hosted_chat.context.context_calibration import (
    TokenCalibration,
)
from workgate_chat.hosted_chat.control_host.compaction import (
    ForegroundCompaction,
)
from workgate_chat.hosted_chat.error_diagnostics import generation_failure
from workgate_chat.hosted_chat.providers.model_discovery import (
    _output_limit,
    _parse_page,
)
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelFinish,
    _usage_frame,
)


class _StubNode:
    def __init__(self) -> None:
        self.checkpoint = SimpleNamespace(
            lease=SimpleNamespace(
                owner="local",
                run_id="run-1",
                database=None,
                detached_task_id=None,
                wakeup_task_id=None,
            ),
            scope=None,
        )

    def current_grant(self) -> tuple[set[str], None]:
        return set(), None

    def validate_model_input(self, _state, _messages) -> None:
        return None


@pytest.mark.parametrize(
    ("status", "content", "expected"),
    [
        (413, b"", True),
        (400, b"not JSON", False),
        (422, b'{"error":"context window exceeded"}', True),
        (429, b'{"error":"context window exceeded"}', False),
    ],
)
def test_http_capacity_error_classification(status, content, expected):
    request = httpx.Request("POST", "https://example.invalid/v1")
    response = httpx.Response(status, request=request, content=content)
    error = httpx.HTTPStatusError(
        "request failed", request=request, response=response
    )
    assert summary_context_rejected(error) is expected


def test_output_ceiling_without_usable_numeric_limit():
    assert (
        rejected_summary_output_limit(
            ValueError("max output tokens must be at most 900"), 100
        )
        == 50
    )
    assert (
        rejected_summary_output_limit(
            ValueError("max output tokens must be positive"), 100
        )
        == 50
    )
    assert (
        rejected_summary_output_limit(
            ValueError("max_tokens must be at most 4096"), 8192
        )
        == 4096
    )


def test_rejected_summary_context_usage_parses_direct_and_combined():
    direct = ValueError(
        "This model's maximum context length is 128000 tokens. "
        "However, your messages resulted in 120000 tokens in the messages."
    )
    assert rejected_summary_context_usage(direct, 16000) == (128000, 120000)

    combined = ValueError(
        "maximum context window is 64,000 tokens; "
        "input and output limit come to at least 70,000 tokens"
    )
    assert rejected_summary_context_usage(combined, 10000) == (64000, 60000)
    assert rejected_summary_context_usage(combined, None) is None


def test_legacy_checkpoint_with_and_without_token_count():
    message = {"summary": "legacy checkpoint", "tokenCount": 12}
    resolved = resolve_checkpoint_message(message)
    assert resolved is not None and resolved["tokenCount"] == 12
    no_count = resolve_checkpoint_message({"summary": "legacy checkpoint"})
    assert no_count is not None and "tokenCount" not in no_count
    marker = {"unexpected": True}
    assert strip_unusable_summary_parts(marker) is marker


def test_context_usage_preserves_unattributed_tool_tokens():
    messages = [
        {"role": "user", "content": "Run a tool"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                None,
                {"id": "unattributed"},
                {"id": "known", "function": {"name": "read"}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "unattributed",
            "content": "Unnamed result",
        },
        {"role": "tool", "tool_call_id": "known", "content": "Named result"},
    ]
    tools = [
        {"type": "function", "function": {"name": "read"}},
        {"type": "web_search"},
    ]
    budget = calculate_budget(messages, tools, 2000)
    breakdown = context_usage_snapshot(messages, tools, 2000)["breakdown"]
    assert breakdown["messageTokens"] == budget.message_tokens
    assert (
        breakdown["toolMessageTokens"]
        > breakdown["toolMessageTokenCounts"]["read"]
    )
    assert set(breakdown["toolMessageTokenCounts"]) == {"read"}
    assert breakdown["toolTokenCounts"] == {"read": budget.tool_schema_tokens}


def test_calibration_rejects_cumulative_overflow():
    maximum = 10**12
    for calibration in (
        TokenCalibration(maximum - 1, 10, 1.0),
        TokenCalibration(10, maximum - 1, 1.0),
    ):
        assert (
            calibration.observe(
                provider_input_tokens=2,
                raw_sent_this_turn=2,
                instruction_overhead=0,
            )
            == calibration
        )


def test_summary_generation_budget_and_limits():
    messages = [{"role": "user", "content": "hello world"}]
    assert summary_generation_budget(messages, None) is None
    assert summary_generation_budget(messages, None, output_limit=4096) == 4096

    estimated = message_token_count(messages[0])
    budget = summary_generation_budget(messages, 1000)
    assert budget == max(0, 1000 * 95 // 100 - estimated)
    assert summary_generation_budget(messages, 1000, output_limit=100) == 100

    limits = SummaryRequestLimits(context_limit=1000, output_limit=500)
    limits.reduce_context(800)
    assert limits.context_limit == 500


def test_model_discovery_extracts_output_limits_and_reasoning_usage():
    models: dict[str, int | None] = {}
    outputs: dict[str, int] = {}
    _parse_page(
        "openai",
        {
            "data": [
                {
                    "id": "gpt-5",
                    "context_length": 400_000,
                    "max_output_tokens": 32_768,
                }
            ]
        },
        models,
        outputs,
    )
    assert models == {"gpt-5": 400_000}
    assert outputs == {"gpt-5": 32_768}
    assert _output_limit({"limit": {"output": 8192}}) == 8192

    openai_usage = _usage_frame(
        "openai",
        {
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "completion_tokens_details": {"reasoning_tokens": 30},
            }
        },
    )
    assert openai_usage is not None and openai_usage.reasoning_tokens == 30

    google_usage = _usage_frame(
        "google",
        {
            "usageMetadata": {
                "promptTokenCount": 200,
                "candidatesTokenCount": 40,
                "thoughtsTokenCount": 60,
            }
        },
    )
    assert google_usage is not None and google_usage.reasoning_tokens == 60


def test_summary_response_error_diagnostics_included_in_generation_failure():
    err = SummaryResponseError(
        "Summarization produced empty output",
        diagnostics=(
            "Requested generation budget: 4096",
            "Finish reason: stop",
        ),
    )
    assert summary_capacity_error(err) is True
    payload = json.loads(generation_failure(err, "run-1"))
    assert "Requested generation budget: 4096" in payload["details"]
    assert "Finish reason: stop" in payload["details"]


@pytest.mark.asyncio
async def test_request_summary_learns_output_limit_and_context_usage():
    seen_limits: list[int | None] = []

    async def fake_stream(
        _profile, _messages, *, max_tokens=None, emit_finish_reason=False
    ):
        del emit_finish_reason
        seen_limits.append(max_tokens)
        if len(seen_limits) == 1:
            raise ValueError("max_output_tokens must be at most 1024")
        if len(seen_limits) == 2:
            raise ValueError(
                "maximum context length is 2000 tokens; "
                "input and output limit come to at least 2500 tokens"
            )
        yield "Adapted summary."
        yield ModelFinish("openai", "stop")

    compaction = ForegroundCompaction(
        _StubNode(),  # type: ignore[arg-type]
        fake_stream,
        preempt=lambda: False,
    )
    limits = SummaryRequestLimits(context_limit=10_000, output_limit=4096)
    # Build a message around ~400 estimated tokens regardless of whether
    # tiktoken is installed (UTF-8 byte fallback counts 1 byte/token).
    unit = message_token_count({"role": "user", "content": "x" * 100}) - 4
    content = "x" * max(100, int(400 * 100 / max(1, unit)))
    summary = await compaction._request_summary(
        SimpleNamespace(provider="openai", model="gpt-5"),
        [{"role": "user", "content": content}],
        limits,
        retry=False,
    )
    assert summary == "Adapted summary."
    assert seen_limits[0] == 4096
    assert seen_limits[1] == 1024
    assert seen_limits[2] is not None and seen_limits[2] < 1024
    assert limits.context_limit == 2000
    assert limits.output_limit == 1024
