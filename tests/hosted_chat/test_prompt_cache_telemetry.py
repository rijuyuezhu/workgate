"""Tests for prompt cache telemetry and tool token attribution (#456)."""

from workgate_chat.hosted_chat.context.context_budget import (
    context_usage_snapshot,
    provider_usage_snapshot,
)
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelUsage,
    _usage_frame,
)


def test_usage_frame_preserves_missing_vs_zero_cache_telemetry() -> None:
    # OpenAI with explicit 0 cached_tokens preserves 0 (not None).
    zero_openai = _usage_frame(
        "openai",
        {
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 0},
            }
        },
    )
    assert zero_openai == ModelUsage(
        "openai", 100, 20, cache_read=0, cache_write=None
    )

    # OpenAI without cache details leaves cache_read as None.
    no_cache_openai = _usage_frame(
        "openai",
        {"usage": {"prompt_tokens": 100, "completion_tokens": 20}},
    )
    assert no_cache_openai == ModelUsage("openai", 100, 20, None, None)

    # DeepSeek-compatible prompt_cache_hit_tokens.
    deepseek = _usage_frame(
        "openai",
        {
            "usage": {
                "prompt_tokens": 200,
                "completion_tokens": 30,
                "prompt_cache_hit_tokens": 150,
            }
        },
    )
    assert deepseek == ModelUsage(
        "openai", 200, 30, cache_read=150, cache_write=None
    )

    # Anthropic message_start + cumulative message_delta.
    start = _usage_frame(
        "anthropic",
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 300,
                    "cache_creation_input_tokens": 100,
                }
            },
        },
    )
    assert start == ModelUsage(
        "anthropic", 450, 1, cache_read=300, cache_write=100
    )
    delta = _usage_frame(
        "anthropic",
        {"type": "message_delta", "usage": {"output_tokens": 42}},
        start,
    )
    assert delta == ModelUsage(
        "anthropic", 450, 42, cache_read=300, cache_write=100
    )

    # Invalid cache count larger than input is cleared rather than crashing.
    overflow = _usage_frame(
        "openai",
        {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 999},
            }
        },
    )
    assert overflow == ModelUsage("openai", 10, 5, None, None)

    # Gemini cachedContentTokenCount.
    gemini = _usage_frame(
        "gemini",
        {
            "usageMetadata": {
                "promptTokenCount": 500,
                "candidatesTokenCount": 40,
                "cachedContentTokenCount": 400,
            }
        },
    )
    assert gemini == ModelUsage(
        "gemini", 500, 40, cache_read=400, cache_write=None
    )


def test_context_usage_snapshot_attributes_tools_and_unknown_window() -> None:
    messages = [
        {"role": "user", "content": "list files"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "list_files", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "a.py\nb.py\nc.py",
        },
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": "Run shell command",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]

    snap = context_usage_snapshot(messages, tools, 4096)
    assert "list_files" in snap["breakdown"]["toolMessageTokenCounts"]
    assert set(snap["breakdown"]["toolTokenCounts"]) == {"list_files", "bash"}
    assert (
        sum(snap["breakdown"]["toolTokenCounts"].values())
        == snap["breakdown"]["toolSchemaTokens"]
    )

    unknown_window = provider_usage_snapshot(
        input_tokens=300,
        output_tokens=25,
        provider="openai",
        model="gpt-5",
        messages=messages,
        tools=tools,
        max_context_tokens=None,
        run_id="run_1",
        cache_read=200,
        cache_write=0,
    )
    assert unknown_window["breakdown"]["maxContextTokens"] == 0
    assert "contextBudget" not in unknown_window
    assert unknown_window["cacheRead"] == 200
    assert unknown_window["cacheWrite"] == 0
    assert "list_files" in unknown_window["breakdown"]["toolMessageTokenCounts"]
