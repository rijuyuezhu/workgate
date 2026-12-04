"""Shared final provider types, SSE framing and request primitives.

Source: upstream v6.0.3 (f0ecf8f8039345f24d0de4402983766787f4574e),
webui/providers.py (03a0f270a4f315f3ac0a473dd60a15cfc58250f2).
See LICENSE.upstream.

Extracted from pinned upstream providers.py to preserve a one-way dependency
graph between the provider protocol adapters.
"""

import hashlib
import json
import re
import re as _re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from dataclasses import replace as _replace
from hashlib import sha256 as _sha256
from urllib.parse import urlsplit, urlunsplit
from urllib.parse import urlsplit as _urlsplit

import httpx

from .. import __version__ as _WORKGATE_VERSION
from .model_oauth import adapter
from .network import provider_client
from .provider_profiles import ProviderRepository

MAX_TOOL_ARGUMENTS = 1024 * 1024
MAX_TOOL_CALLS = 128
MAX_SSE_FRAME_CHARS = 8 * 1024 * 1024


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    model: str
    url: str
    token: str = field(repr=False)
    timeout_s: float = 180.0
    sampling: dict = field(default_factory=dict)
    account_channel: str | None = None
    account_id: str | None = None
    auth_method: str | None = None
    channel: str | None = None
    allow_private_http: bool = False
    session_id: str | None = None
    account_repository: ProviderRepository | None = field(
        default=None, repr=False, compare=False
    )
    virtual_repository: ProviderRepository | None = field(
        default=None, repr=False, compare=False
    )
    max_output_tokens: int | None = None


def provider_scope(config: ProviderConfig) -> str:
    """Bind opaque replay metadata to the originating channel and credential."""
    return hashlib.sha256(
        json.dumps(
            [
                config.channel,
                config.provider,
                config.url,
                config.model,
                config.account_id or config.token,
            ]
        ).encode()
    ).hexdigest()


def validate_account_config(config: ProviderConfig) -> bool:
    """Require an explicit account capability, never infer it from an endpoint."""
    if not any(
        (
            config.account_id,
            config.auth_method,
            config.account_channel,
            config.account_repository,
        )
    ):
        return False
    if (
        not config.account_id
        or not config.account_channel
        or not config.auth_method
        or config.account_repository is None
        or config.channel != config.account_channel
        or config.token
        or config.allow_private_http
    ):
        raise ValueError("Account authorization service is not available")
    auth = adapter(config.auth_method)
    if (
        config.provider != auth.protocol
        or config.url != auth.base_url + "/responses"
    ):
        raise ValueError(
            "Account authorization cannot be used at a different API endpoint"
        )
    return True


def provider_http_client(config: ProviderConfig) -> httpx.AsyncClient:
    validate_account_config(config)
    url = urlsplit(config.url)
    if url.fragment or (
        url.query and (config.provider != "google" or url.query != "alt=sse")
    ):
        raise ValueError("Invalid provider request URL")
    base = urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    timeout = httpx.Timeout(
        connect=20, read=config.timeout_s, write=30, pool=10
    )
    return provider_client(
        base, allow_private_http=config.allow_private_http, timeout=timeout
    )


async def _data_frames(response) -> AsyncIterator[str]:
    """Parse multi-line SSE data frames, ignoring comments and heartbeat lines."""
    data: list[str] = []
    size = 0
    async for raw in response.aiter_lines():
        line = raw.rstrip("\r")
        if line == "":
            if data:
                yield "\n".join(data)
                data.clear()
                size = 0
        elif line.startswith("data:"):
            part = line[5:].lstrip(" ")
            size += len(part) + 1
            if size > MAX_SSE_FRAME_CHARS:
                raise ValueError("Provider SSE frame exceeds size limit")
            data.append(part)
    if data:
        yield "\n".join(data)


class UnsupportedImageInput(Exception):
    """Explicit pre-output provider rejection of image input."""


def image_input_rejected(problem: str) -> bool:
    text = problem.lower()
    return bool(
        re.search(
            r"(?:image|vision|multimodal|input_image|image_url).{0,100}"
            r"(?:not support|unsupported|not allowed|not enabled|only supports text)"
            r"|(?:not support|unsupported|not allowed|only supports text).{0,100}"
            r"(?:image|vision|multimodal|input_image|image_url)"
            r"|(?:text.only model|only text input)",
            text,
            re.DOTALL,
        )
    )


async def check_image_response(response) -> None:
    if response.status_code in {400, 415, 422}:
        problem = (await response.aread())[:8192].decode(
            "utf-8", errors="replace"
        )
        if image_input_rejected(problem):
            raise UnsupportedImageInput("Provider does not support image input")
    response.raise_for_status()


@asynccontextmanager
async def _provider_stream(client, url: str, *, body: dict, headers: dict):
    """Fallback only for a rejected streaming-usage option before any output."""
    for attempt in range(2):
        async with client.stream(
            "POST", url, json=body, headers=headers
        ) as response:
            if (
                attempt == 0
                and response.status_code in {400, 422}
                and "stream_options" in body
            ):
                problem = bytearray()
                async for chunk in response.aiter_bytes():
                    problem.extend(chunk[: 4096 - len(problem)])
                    if len(problem) >= 4096:
                        break
                lower = problem.lower()
                if (
                    b"stream_options" in lower or b"include_usage" in lower
                ) and any(
                    word in lower
                    for word in (
                        b"unsupported",
                        b"not support",
                        b"unknown",
                        b"unrecognized",
                        b"not allowed",
                        b"extra",
                    )
                ):
                    body = {
                        key: value
                        for key, value in body.items()
                        if key != "stream_options"
                    }
                    continue
            await check_image_response(response)
            yield response
            return
    raise RuntimeError("Model provider rejected usage fallback")


def _anthropic_omits_sampling_parameters(model: str) -> bool:
    """Match LibreChat model-aware sampling restrictions for newer Claude models.

    Builder hides incompatible controls but retains saved Agent parameters.
    Accept both Claude version naming formats; do not parse model dates as minors.
    """
    if re.search(r"claude-(?:fable|mythos)[-.]?\d", model):
        return True
    for family, minimum in (
        ("opus", (4, 7)),
        ("sonnet", (5, 0)),
        ("haiku", (5, 5)),
    ):
        expressions = (
            rf"claude-{family}[-.]?(\d+)(?:[-.](\d{{1,2}})(?!\d))?",
            rf"claude-(\d+)(?:[-.](\d{{1,2}})(?!\d))?-{family}",
        )
        for expression in expressions:
            match = re.search(expression, model)
            if match and (int(match[1]), int(match[2] or 0)) >= minimum:
                return True
    return False


@dataclass(frozen=True)
class ModelFinish:
    """Provider-reported stop reason, emitted only to explicit summary callers."""

    provider: str
    reason: str


@dataclass(frozen=True)
class ModelUsage:
    """Confirmed provider token counts, never a local token estimate."""

    provider: str
    input_tokens: int
    output_tokens: int
    cache_read: int | None = None
    cache_write: int | None = None
    channel: str | None = None
    model: str | None = None
    reasoning_tokens: int | None = None


def _usage_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10**12 else None


def _usage_frame(
    provider: str, event: dict, previous: ModelUsage | None = None
) -> ModelUsage | None:
    cached_read: int | None = None
    cached_write: int | None = None
    reasoning_tokens: int | None = None
    if provider == "openai":
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return previous
        raw_input = usage.get("prompt_tokens", usage.get("input_tokens"))
        raw_output = usage.get("completion_tokens", usage.get("output_tokens"))
        output_details = usage.get(
            "completion_tokens_details", usage.get("output_tokens_details")
        )
        if isinstance(output_details, dict):
            reasoning_tokens = _usage_count(
                output_details.get("reasoning_tokens")
            )
        details = usage.get(
            "prompt_tokens_details", usage.get("input_tokens_details")
        )
        if isinstance(details, dict):
            cached_read = _usage_count(details.get("cached_tokens"))
        if cached_read is None:
            cached_read = _usage_count(usage.get("prompt_cache_hit_tokens"))
    elif provider == "anthropic":
        kind = event.get("type")
        if kind == "message_start":
            metadata = event.get("message")
            usage = (
                metadata.get("usage") if isinstance(metadata, dict) else None
            )
            previous = None
        elif kind == "message_delta":
            usage = event.get("usage")
        else:
            return previous
        if not isinstance(usage, dict):
            return previous
        cached_read = _usage_count(
            usage.get(
                "cache_read_input_tokens",
                previous.cache_read if previous else None,
            )
        )
        cached_write = _usage_count(
            usage.get(
                "cache_creation_input_tokens",
                previous.cache_write if previous else None,
            )
        )
        if any(
            key in usage and _usage_count(usage[key]) is None
            for key in (
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        ):
            return previous
        ordinary = _usage_count(usage.get("input_tokens"))
        if "input_tokens" in usage and ordinary is None:
            return previous
        if ordinary is None and previous is not None:
            ordinary = (
                previous.input_tokens
                - (previous.cache_read or 0)
                - (previous.cache_write or 0)
            )
        raw_input = (
            ordinary + (cached_read or 0) + (cached_write or 0)
            if ordinary is not None
            else None
        )
        raw_output = usage.get(
            "output_tokens", previous.output_tokens if previous else None
        )
    else:
        usage = event.get("usageMetadata")
        if not isinstance(usage, dict):
            return previous
        raw_input = usage.get("promptTokenCount")
        raw_output = usage.get("candidatesTokenCount")
        reasoning_tokens = _usage_count(usage.get("thoughtsTokenCount"))
        cached_read = _usage_count(usage.get("cachedContentTokenCount"))
    confirmed_input = _usage_count(raw_input)
    confirmed_output = _usage_count(raw_output)
    if confirmed_input is None or confirmed_output is None:
        return previous
    if (cached_read or 0) + (cached_write or 0) > confirmed_input:
        cached_read = cached_write = None
    return ModelUsage(
        provider,
        confirmed_input,
        confirmed_output,
        cached_read,
        cached_write,
        reasoning_tokens=reasoning_tokens,
    )


def _openai_reasoning_fragments(delta: dict) -> list[str]:
    """Extract visible reasoning from common OpenAI-compatible chat deltas.

    Prefer the single text field when vendors also send structured copies;
    encrypted reasoning, signatures and token counts are not readable text.
    """
    for key in ("reasoning_content", "reasoning"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            return [value]
    details = delta.get("reasoning_details")
    if not isinstance(details, list):
        return []
    return [
        part["text"]
        for part in details
        if isinstance(part, dict)
        and part.get("type") in {"reasoning.text", "text"}
        and isinstance(part.get("text"), str)
        and part["text"]
    ]


@dataclass(frozen=True)
class ModelThought:
    """Provider reasoning event stored in canonical history, never UI answer text."""

    kind: str
    text: str = ""
    signature: str = field(default="", repr=False)
    data: str = field(default="", repr=False)
    provider_data: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelToolCall:
    """A complete model-requested function call, never partial SSE input."""

    call_id: str
    name: str
    arguments: dict
    provider_data: dict | None = field(default=None, repr=False)

    def history_metadata(self) -> dict:
        return (
            {"provider_data": self.provider_data} if self.provider_data else {}
        )


def complete_tool_batch(calls: list[ModelToolCall]) -> list[ModelToolCall]:
    """Validate the whole proposal before releasing any tool calls."""
    ids = set()
    if len(calls) > MAX_TOOL_CALLS:
        raise ValueError("Too many model tool calls")
    for call in calls:
        if (
            not isinstance(call.call_id, str)
            or not call.call_id
            or len(call.call_id) > 1024
            or call.call_id in ids
        ):
            raise ValueError("Invalid or duplicate model tool call ID")
        if (
            not isinstance(call.name, str)
            or not call.name
            or len(call.name) > 1024
        ):
            raise ValueError("Invalid model tool name")
        if (
            not isinstance(call.arguments, dict)
            or len(json.dumps(call.arguments, allow_nan=False))
            > MAX_TOOL_ARGUMENTS
        ):
            raise ValueError("Invalid or oversized model tool arguments")
        ids.add(call.call_id)
    return calls


MODEL_USER_AGENT = f"workgate/{_WORKGATE_VERSION}"


def bind_model_session(
    config: ProviderConfig, conversation_id: str, namespace: str = ""
) -> ProviderConfig:
    """Keep a stable model session per conversation and independent task."""
    session_id = (
        _sha256(f"{conversation_id}\0{namespace}".encode()).hexdigest()
        if namespace
        else conversation_id
    )
    return _replace(config, session_id=session_id)


def _official_endpoint(
    config: ProviderConfig, host: str, path: str, *, prefix: bool = False
) -> bool:
    url = _urlsplit(config.url)
    return (
        url.scheme == "https"
        and url.hostname == host
        and url.port in (None, 443)
        and not url.username
        and not url.password
        and (url.path.startswith(path) if prefix else url.path == path)
    )


def _chatgpt_session_endpoint(config: ProviderConfig) -> bool:
    return config.provider == "openai-responses" and (
        _official_endpoint(
            config, "chatgpt.com", "/backend-api/codex/responses"
        )
        or (
            config.auth_method == "chatgpt"
            and _official_endpoint(config, "api.openai.com", "/v1/responses")
        )
    )


def _cache_session_id(config: ProviderConfig) -> str | None:
    session_id = config.session_id
    if session_id and not _re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", session_id):
        return _sha256(session_id.encode()).hexdigest()
    return session_id


def model_request_headers(config: ProviderConfig) -> dict[str, str]:
    headers = {
        "accept": "text/event-stream",
        "content-type": "application/json",
        "User-Agent": MODEL_USER_AGENT,
    }
    session_id = _cache_session_id(config)
    if _official_endpoint(config, "opencode.ai", "/inference/", prefix=True):
        headers["x-opencode-client"] = "workgate"
        if session_id:
            headers["x-opencode-session"] = session_id
    elif _official_endpoint(config, "openrouter.ai", "/api/v1/", prefix=True):
        headers["HTTP-Referer"] = "https://github.com/rijuyuezhu/workgate"
        headers["X-OpenRouter-Title"] = "Workgate"
        if session_id:
            headers["x-session-id"] = session_id
    elif session_id and _chatgpt_session_endpoint(config):
        headers["session-id"] = session_id
    return headers


def _openai_legacy_cache_model(model: str) -> bool:
    return bool(
        _re.match(
            r"^(?:gpt-4o|gpt-4\.1|gpt-5(?:\.[0-5])?|o[134])(?:-|$)", model
        )
    )


def apply_model_cache_options(config: ProviderConfig, body: dict) -> None:
    """Enable the official provider's cache mechanism without changing messages."""
    session_id = _cache_session_id(config)
    if not session_id:
        return
    if (
        config.provider in {"openai", "openai-responses"}
        and not _chatgpt_session_endpoint(config)
        and any(
            _official_endpoint(config, "api.openai.com", path)
            for path in ("/v1/chat/completions", "/v1/responses")
        )
        and _openai_legacy_cache_model(config.model)
    ):
        body["prompt_cache_key"] = session_id
    elif config.provider == "anthropic" and _official_endpoint(
        config, "api.anthropic.com", "/v1/messages"
    ):
        body["cache_control"] = {"type": "ephemeral"}
