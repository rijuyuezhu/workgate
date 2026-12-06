"""Final model streaming adapters, using explicit Workgate provider profiles.

Source: upstream v6.0.3 (f0ecf8f8039345f24d0de4402983766787f4574e),
webui/providers.py (03a0f270a4f315f3ac0a473dd60a15cfc58250f2).
See LICENSE.upstream.
"""

import json
from collections.abc import AsyncIterator
from urllib.parse import quote, urlsplit

from ..subagents.virtual_channel_graph import physical_members
from ..subagents.virtual_channels import stream_virtual
from ..tools.mcp_projection import openai_wire_messages
from ..web.network import validate_provider_endpoint
from .provider_common import (
    MAX_TOOL_ARGUMENTS,
    MAX_TOOL_CALLS,
    ModelFinish,
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    _anthropic_omits_sampling_parameters,
    _data_frames,
    _openai_reasoning_fragments,
    _provider_stream,
    _usage_frame,
    apply_model_cache_options,
    complete_tool_batch,
    model_request_headers,
    provider_http_client,
    provider_scope,
)
from .provider_common import (
    MODEL_USER_AGENT as MODEL_USER_AGENT,
)
from .provider_common import (
    UnsupportedImageInput as UnsupportedImageInput,
)
from .provider_common import (
    bind_model_session as bind_model_session,
)
from .provider_common import (
    check_image_response as check_image_response,
)
from .provider_common import (
    image_input_rejected as image_input_rejected,
)
from .provider_profiles import ProviderRepository, canonical_channel, configured
from .provider_responses import stream_responses
from .provider_tool_protocols import native_messages, stream_native_tools


def selected_provider(payload: dict, agent: dict | None = None) -> str:
    """Use the exact configured endpoint identity for history and Agents."""
    selected = (agent or {}).get("provider") or payload.get("provider")
    if selected:
        return canonical_channel(str(selected))
    endpoint = payload.get("endpoint")
    return (
        canonical_channel(endpoint)
        if isinstance(endpoint, str) and endpoint not in {"agents", ""}
        else "openai"
    )


def provider_config(
    repo: ProviderRepository,
    provider: str,
    model: str | None = None,
    *,
    allow_account: bool = False,
) -> ProviderConfig:
    value = repo.profile(provider)
    kind = value["provider"]
    if kind == "virtual":
        if not model and not value["models"]:
            raise ValueError("No available models in this channel")
        name = model or value["models"][0]
        if name not in value.get("routes", {}):
            raise ValueError("Unknown virtual model")
        members = physical_members(
            value, name, lookup=lambda ch: repo.profile(ch, effective=False)
        )
        if not any(configured(stored) for _, stored in members):
            raise ValueError("Virtual model has no configured members")
        output_limits = [
            n
            for member, stored in members
            if type(
                n := (stored.get("model_output_limits") or {}).get(
                    member["model"]
                )
            )
            is int
            and n > 0
        ]
        return ProviderConfig(
            "virtual",
            name,
            "",
            "",
            sampling=(value.get("model_sampling") or {}).get(name, {}),
            channel=value["name"],
            virtual_repository=repo,
            max_output_tokens=min(output_limits, default=None),
        )
    token, base = value.get("api_key", ""), value["base_url"]
    private_http = value.get("allow_private_http", False)
    validate_provider_endpoint(base, allow_private_http=private_http)
    plugin = value.get("provider_plugin")
    if value.get("oauth_id") and not plugin:
        raise ValueError(
            "Legacy account channel: reconnect with a provider plugin"
        )
    if not model and not value["models"]:
        raise ValueError("No available models in this channel")
    name = model or value["models"][0]
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 200
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError("Invalid model identifier")
    binding = None
    wire_name = name
    if plugin:
        if name not in plugin["models"]:
            raise ValueError("Model is not available in the provider plugin")
        wire_name = plugin["models"][name]
        binding = {
            "plugin": plugin["plugin"],
            "provider": plugin["provider"],
            "identity": plugin.get("identity"),
            "channel": value["name"],
            "model": name,
            "wire_model": wire_name,
        }
    if kind in {"openai", "openai-responses"}:
        if (
            not token
            and not binding
            and not value.get("keyless")
            and urlsplit(base).hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("An OpenAI-compatible model API key is required")
        url = base.rstrip("/") + (
            "/responses" if kind == "openai-responses" else "/chat/completions"
        )
    elif kind == "anthropic":
        if not token and not binding:
            raise ValueError("An Anthropic model API key is required")
        url = base.rstrip("/") + "/messages"
    elif kind == "google":
        if not token and not binding:
            raise ValueError("A Gemini model API key is required")
        if any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
            for char in wire_name
        ):
            raise ValueError("Unsupported Gemini model identifier")
        url = (
            base.rstrip("/")
            + f"/models/{quote(wire_name)}:streamGenerateContent?alt=sse"
        )
    else:
        raise ValueError("Unsupported model provider")
    return ProviderConfig(
        kind,
        name,
        url,
        token,
        sampling=(value.get("model_sampling") or {}).get(name, {}),
        account_id=plugin.get("identity") if plugin else None,
        channel=value.get("name", kind),
        allow_private_http=private_http,
        max_output_tokens=(value.get("model_output_limits") or {}).get(name),
        plugin=binding,
        plugin_repository=repo if binding else None,
    )


async def stream_model(
    config: ProviderConfig,
    messages: list[dict],
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    emit_finish_reason: bool = False,
) -> AsyncIterator[str | ModelUsage | ModelFinish | ModelThought]:
    """Stream user-visible answer text without buffering the provider response."""
    if config.provider == "virtual":
        repo = config.virtual_repository
        if repo is None or not config.channel:
            raise ValueError("Virtual channel repository is not available")
        async for event in stream_virtual(
            config.channel,
            config.model,
            messages,
            lookup=lambda ch: repo.profile(ch, effective=False),
            resolve_provider=lambda ch, m: (
                bind_model_session(
                    provider_config(repo, ch, m, allow_account=True),
                    config.session_id,
                )
                if config.session_id
                else provider_config(repo, ch, m, allow_account=True)
            ),
            transport=stream_model,
            session=config.session_id,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            emit_finish_reason=emit_finish_reason,
        ):
            yield event
        return
    if config.provider == "openai-responses":
        async for event in stream_responses(
            config,
            messages,
            tools=[],
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            emit_finish_reason=emit_finish_reason,
        ):
            if isinstance(event, ModelToolCall):
                raise ValueError("Unexpected tool call in text-only stream")
            yield event
        return

    headers = model_request_headers(config)
    body: dict = {"model": config.model, "stream": True}
    if config.provider == "openai":
        if config.token:
            headers["Authorization"] = f"Bearer {config.token}"
        # Local OpenAI-compatible servers may run without an API key. An
        # empty `Bearer ` value is illegal HTTP and breaks streaming.
        body["messages"] = openai_wire_messages(messages)
        if max_tokens is not None:
            body["max_completion_tokens"] = max_tokens
        body["stream_options"] = {"include_usage": True}
        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
    elif config.provider == "anthropic":
        headers["x-api-key"] = config.token
        headers["anthropic-version"] = "2023-06-01"
        items, instructions = native_messages(
            messages, "anthropic", scope=provider_scope(config)
        )
        body = {
            "model": config.model,
            "messages": items,
            "max_tokens": max_tokens if max_tokens is not None else 16384,
            "stream": True,
        }
        if instructions:
            body["system"] = instructions
        if not _anthropic_omits_sampling_parameters(config.model):
            if temperature is not None:
                body["temperature"] = temperature
            if top_p is not None:
                body["top_p"] = top_p
    elif config.provider == "google":
        headers["x-goog-api-key"] = config.token
        items, instructions = native_messages(
            messages, "google", scope=provider_scope(config)
        )
        body = {"contents": items, "generationConfig": {}}
        if max_tokens is not None:
            body["generationConfig"]["maxOutputTokens"] = max_tokens
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        if temperature is not None:
            body["generationConfig"]["temperature"] = temperature
        if top_p is not None:
            body["generationConfig"]["topP"] = top_p
    else:
        raise ValueError("Unsupported model provider")
    usage_snapshot = None
    finish_reason = None
    async with (
        provider_http_client(config) as http,
        _provider_stream(
            http, config.url, body=body, headers=headers
        ) as response,
    ):
        async for frame in _data_frames(response):
            if frame == "[DONE]":
                break
            try:
                event = json.loads(frame)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if "error" in event or event.get("type") == "error":
                raise RuntimeError(
                    "Model provider rejected the generation request"
                )
            usage_snapshot = _usage_frame(
                config.provider, event, usage_snapshot
            )
            if config.provider == "openai":
                for choice in event.get("choices", []):
                    if isinstance(choice.get("finish_reason"), str):
                        finish_reason = choice["finish_reason"]
                    delta = choice.get("delta") or {}
                    for thought in _openai_reasoning_fragments(delta):
                        yield ModelThought("thinking", text=thought)
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        yield content
                    elif isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and isinstance(
                                part.get("text"), str
                            ):
                                yield part["text"]
            elif config.provider == "anthropic":
                if event.get("type") == "message_delta":
                    reason = (event.get("delta") or {}).get("stop_reason")
                    if isinstance(reason, str):
                        finish_reason = reason
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "thinking_delta" and isinstance(
                        delta.get("thinking"), str
                    ):
                        yield ModelThought("thinking", text=delta["thinking"])
                    elif delta.get("type") == "signature_delta" and isinstance(
                        delta.get("signature"), str
                    ):
                        yield ModelThought(
                            "signature",
                            signature=delta["signature"],
                            provider_data={"scope": provider_scope(config)},
                        )
                    text = delta.get("text")
                    if isinstance(text, str) and text:
                        yield text
            else:
                for candidate in event.get("candidates", []):
                    if isinstance(candidate.get("finishReason"), str):
                        finish_reason = candidate["finishReason"]
                    for part in (candidate.get("content") or {}).get(
                        "parts", []
                    ):
                        text = part.get("text")
                        if isinstance(text, str) and text:
                            if part.get("thought"):
                                yield ModelThought("thinking", text=text)
                            else:
                                yield text

    if usage_snapshot is not None:
        yield usage_snapshot
    if emit_finish_reason:
        yield ModelFinish(config.provider, finish_reason or "unknown")


async def stream_model_with_tools(
    config: ProviderConfig,
    messages: list[dict],
    *,
    tools: list[dict],
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
) -> AsyncIterator[
    str | ModelToolCall | ModelUsage | ModelThought | ModelFinish
]:
    """Stream text and complete, validated tool proposals for each protocol."""
    if config.provider == "virtual":
        repo = config.virtual_repository
        if repo is None or not config.channel:
            raise ValueError("Virtual channel repository is not available")
        async for event in stream_virtual(
            config.channel,
            config.model,
            messages,
            lookup=lambda ch: repo.profile(ch, effective=False),
            resolve_provider=lambda ch, m: (
                bind_model_session(
                    provider_config(repo, ch, m, allow_account=True),
                    config.session_id,
                )
                if config.session_id
                else provider_config(repo, ch, m, allow_account=True)
            ),
            transport=stream_model_with_tools,
            session=config.session_id,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
        ):
            yield event
        return
    if config.provider == "openai-responses":
        async for event in stream_responses(
            config,
            messages,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
        ):
            yield event
        return
    if tools and config.provider in {"anthropic", "google"}:
        async for event in stream_native_tools(
            config,
            messages,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
        ):
            yield event
        return
    if not tools or config.provider != "openai":
        async for event in stream_model(
            config,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
        ):
            yield event
        return

    messages = openai_wire_messages(messages)
    headers = model_request_headers(config)
    if config.token:
        headers["Authorization"] = f"Bearer {config.token}"
    body: dict = {
        "model": config.model,
        "stream": True,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "parallel_tool_calls": True,
    }
    if max_tokens is not None:
        body["max_completion_tokens"] = max_tokens
    body["stream_options"] = {"include_usage": True}
    if temperature is not None:
        body["temperature"] = temperature
    if top_p is not None:
        body["top_p"] = top_p
    pending: dict[int, dict[str, str]] = {}
    apply_model_cache_options(config, body)
    terminal = False
    finish_reason = None
    usage_snapshot = None
    async with (
        provider_http_client(config) as client,
        _provider_stream(
            client, config.url, body=body, headers=headers
        ) as response,
    ):
        async for frame in _data_frames(response):
            if frame == "[DONE]":
                terminal = True
                break
            try:
                event = json.loads(frame)
            except json.JSONDecodeError as exc:
                raise ValueError("Invalid provider tool SSE frame") from exc
            if not isinstance(event, dict):
                raise ValueError("Invalid provider tool SSE event")
            if "error" in event or event.get("type") == "error":
                raise RuntimeError(
                    "Model provider rejected the generation request"
                )
            usage_snapshot = _usage_frame(
                config.provider, event, usage_snapshot
            )
            for choice in event.get("choices", [])[:1]:
                reason = choice.get("finish_reason")
                delta = choice.get("delta") or {}
                if finish_reason is not None and delta.get("tool_calls"):
                    raise ValueError("Tool fragment arrived after model finish")
                if isinstance(reason, str):
                    if finish_reason is not None and reason != finish_reason:
                        raise ValueError("Conflicting model finish reasons")
                    finish_reason = reason
                for thought in _openai_reasoning_fragments(delta):
                    yield ModelThought("thinking", text=thought)
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield content
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(
                            part.get("text"), str
                        ):
                            yield part["text"]
                for fragment in delta.get("tool_calls") or []:
                    index = fragment.get("index")
                    if (
                        type(index) is not int
                        or not 0 <= index < MAX_TOOL_CALLS
                    ):
                        raise ValueError("Invalid model tool call index")
                    tool = pending.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    function = fragment.get("function") or {}
                    for key, value in (
                        ("id", fragment.get("id")),
                        ("name", function.get("name")),
                        ("arguments", function.get("arguments")),
                    ):
                        if value is not None:
                            if not isinstance(value, str):
                                raise ValueError("Invalid model tool fragment")
                            tool[key] += value
                    if len(tool["id"]) > 1024 or len(tool["name"]) > 1024:
                        raise ValueError(
                            "Model tool identity exceeds size limit"
                        )
                    if len(tool["arguments"]) > MAX_TOOL_ARGUMENTS:
                        raise ValueError(
                            "Model tool arguments exceed size limit"
                        )
    if pending and not (
        finish_reason == "tool_calls" or (terminal and finish_reason is None)
    ):
        raise ValueError("Model stream ended without a complete tool batch")
    calls = []
    for index in sorted(pending):
        tool = pending[index]
        if not tool["id"] or not tool["name"]:
            raise ValueError("Incomplete model tool call")
        try:
            params = json.loads(tool["arguments"])
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON in model tool call") from exc
        if not isinstance(params, dict):
            raise ValueError("Model tool arguments must be an object")
        calls.append(ModelToolCall(tool["id"], tool["name"], params))
    for call in complete_tool_batch(calls):
        yield call
    if usage_snapshot is not None:
        yield usage_snapshot
