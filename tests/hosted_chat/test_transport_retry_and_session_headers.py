"""Tests for #450 model transport retry backoff and #486 stable session headers."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx

from workgate.hosted_chat.agent_runtime import (
    _model_retry_delay,
    _retryable_model_error,
)
from workgate.hosted_chat.provider_common import ProviderConfig
from workgate.hosted_chat.provider_errors import ProviderStreamError
from workgate.hosted_chat.providers import (
    MODEL_USER_AGENT,
    apply_model_cache_options,
    bind_model_session,
    model_request_headers,
)


def _http_err(
    status: int, headers: dict[str, str] | None = None
) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(status, request=req, headers=headers or {})
    return httpx.HTTPStatusError("err", request=req, response=resp)


def test_retryable_model_error_and_retry_after_delay() -> None:
    assert _retryable_model_error(
        ProviderStreamError("err", code="rate_limit_exceeded")
    )
    assert not _retryable_model_error(
        ProviderStreamError("err", code="invalid_api_key")
    )
    assert _retryable_model_error(_http_err(429))
    assert not _retryable_model_error(_http_err(400))
    assert _retryable_model_error(httpx.WriteTimeout("w"))

    # ProviderStreamError gets jitter in [delay, 1.25 * delay].
    d_stream = _model_retry_delay(
        ProviderStreamError("err", code="overloaded"), 0
    )
    assert 1.0 <= d_stream <= 1.25

    # Integer Retry-After honored and capped at 120s.
    assert _model_retry_delay(_http_err(429, {"Retry-After": "15"}), 0) == 15.0
    assert (
        _model_retry_delay(_http_err(429, {"Retry-After": "999"}), 0) == 120.0
    )

    # HTTP-date Retry-After parsed; invalid header falls back to base delay.
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=20))
    assert (
        _model_retry_delay(_http_err(429, {"Retry-After": future}), 0) >= 15.0
    )
    assert (
        _model_retry_delay(_http_err(429, {"Retry-After": "not-a-date"}), 0)
        == 1.0
    )


def test_bind_model_session_headers_and_cache_options() -> None:
    base = ProviderConfig(
        provider="openai",
        model="gpt-4.1",
        url="https://api.openai.com/v1/chat/completions",
        token="tok",
    )
    bound = bind_model_session(base, "conv-1")
    assert bound.session_id == "conv-1"
    ns_bound = bind_model_session(base, "conv-1", namespace="/subagent:1")
    assert ns_bound.session_id is not None and ns_bound.session_id != "conv-1"

    body: dict = {}
    apply_model_cache_options(bound, body)
    assert body["prompt_cache_key"] == "conv-1"

    # Non-legacy model does not inject prompt_cache_key.
    future_body: dict = {}
    apply_model_cache_options(
        bind_model_session(
            ProviderConfig("openai", "gpt-6", base.url, "tok"), "conv-1"
        ),
        future_body,
    )
    assert "prompt_cache_key" not in future_body

    # Anthropic official endpoint enables ephemeral cache_control.
    anth = bind_model_session(
        ProviderConfig(
            "anthropic",
            "claude-sonnet-4",
            "https://api.anthropic.com/v1/messages",
            "tok",
        ),
        "conv-1",
    )
    anth_body: dict = {}
    apply_model_cache_options(anth, anth_body)
    assert anth_body["cache_control"] == {"type": "ephemeral"}

    # OpenRouter, OpenCode, and ChatGPT Codex session headers.
    or_headers = model_request_headers(
        bind_model_session(
            ProviderConfig(
                "openai",
                "m",
                "https://openrouter.ai/api/v1/chat/completions",
                "tok",
            ),
            "conv with spaces",
        )
    )
    assert or_headers["User-Agent"] == MODEL_USER_AGENT
    assert or_headers["X-OpenRouter-Title"] == "Workgate"
    assert len(or_headers["x-session-id"]) == 64

    oc_headers = model_request_headers(
        bind_model_session(
            ProviderConfig(
                "openai", "m", "https://opencode.ai/inference/v1/chat", "tok"
            ),
            "conv-1",
        )
    )
    assert oc_headers["x-opencode-client"] == "workgate"
    assert oc_headers["x-opencode-session"] == "conv-1"

    cg_headers = model_request_headers(
        bind_model_session(
            ProviderConfig(
                "openai-responses",
                "gpt-5",
                "https://chatgpt.com/backend-api/codex/responses",
                "tok",
            ),
            "conv-1",
        )
    )
    assert cg_headers["session-id"] == "conv-1"
