"""Dispatch logical models through a DAG of virtual and physical channels."""

import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Any

import httpx

from .model_oauth import ReauthorizationRequired
from .provider_common import (
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    provider_scope,
)
from .provider_errors import ProviderStreamError

STRATEGIES = (
    "priority",
    "round_robin",
    "weighted_round_robin",
    "least_connections",
    "least_latency",
)
_MAX_AFFINITY_ENTRIES = 8192


class VirtualUnavailable(RuntimeError):
    """No member currently accepts the request; normal model backoff applies."""


@dataclass
class Health:
    active: int = 0
    cooldown: float = 0.0
    latency: float | None = None


_health: dict[tuple[str, str], Health] = {}
_cursors: dict[tuple[str, str], int] = {}
_affinity: OrderedDict[tuple[str, str, str], tuple[str, str]] = OrderedDict()


def reset_virtual_state() -> None:
    """Clear in-memory routing health, cursors, and affinity (test helper)."""
    _health.clear()
    _cursors.clear()
    _affinity.clear()


def member_key(member: dict[str, Any]) -> tuple[str, str]:
    return str(member["channel"]), str(member["model"])


def direct_members(
    value: dict[str, Any],
    model: str,
    *,
    lookup: Callable[[str], dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    result: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for member in (value.get("routes") or {}).get(model, []):
        try:
            stored = lookup(str(member["channel"]))
            if member["model"] in stored.get("models", ()):
                result.append((member, stored))
        except KeyError, ValueError:
            continue
    return result


def physical_members(
    value: dict[str, Any],
    model: str,
    *,
    lookup: Callable[[str], dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Visit each reachable physical model once; never follow a cyclic branch."""
    visited: set[tuple[str, str]] = set()
    leaves: set[tuple[str, str]] = set()
    result: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def walk(node: dict[str, Any], target: str, path: frozenset[str]) -> None:
        name = str(node["name"])
        key = (name, target)
        if name in path or key in visited:
            return
        visited.add(key)
        for member, stored in direct_members(node, target, lookup=lookup):
            if stored.get("provider") == "virtual":
                walk(stored, str(member["model"]), path | {name})
            else:
                mk = member_key(member)
                if mk not in leaves:
                    leaves.add(mk)
                    result.append((member, stored))

    walk(value, model, frozenset())
    return result


def context_windows(
    value: dict[str, Any],
    *,
    lookup: Callable[[str], dict[str, Any]],
) -> dict[str, int]:
    result: dict[str, int] = {}
    for model in value.get("models", ()):
        members = physical_members(value, str(model), lookup=lookup)
        limits = [
            (stored.get("model_contexts") or {}).get(member["model"])
            for member, stored in members
        ]
        int_limits = [
            limit for limit in limits if type(limit) is int and limit > 0
        ]
        if limits and len(int_limits) == len(limits):
            result[str(model)] = min(int_limits)
    return result


def choose(
    value: dict[str, Any],
    model: str,
    candidates: list[dict[str, Any]],
    session: str | None = None,
) -> dict[str, Any]:
    key = (str(value["name"]), model)
    if value.get("session_affinity", True) and session is not None:
        previous = _affinity.get((*key, session))
        if previous is not None:
            for member in candidates:
                if member_key(member) == previous:
                    return member
    strategy = value.get("strategy", "priority")
    if strategy == "priority":
        return candidates[0]
    if strategy == "least_connections":
        return min(
            candidates,
            key=lambda m: _health.setdefault(member_key(m), Health()).active,
        )
    if strategy == "least_latency":
        # Sample unobserved members before comparing exponentially smoothed TTFT.
        return min(
            candidates,
            key=lambda m: (
                _health.setdefault(member_key(m), Health()).latency is not None,
                _health[member_key(m)].latency or 0.0,
                _health[member_key(m)].active,
            ),
        )
    # A cursor is scoped to the virtual model, not the channel as a whole.
    total = sum(
        int(m.get("weight", 1)) if strategy == "weighted_round_robin" else 1
        for m in candidates
    )
    cursor = _cursors.get(key, 0) % max(1, total)
    _cursors[key] = (cursor + 1) % max(1, total)
    for member in candidates:
        cursor -= (
            int(member.get("weight", 1))
            if strategy == "weighted_round_robin"
            else 1
        )
        if cursor < 0:
            return member
    return candidates[-1]


def cooldown_for(error: Exception) -> float | None:
    if isinstance(error, ReauthorizationRequired):
        return 300.0
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 429:
            retry_after = error.response.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                return float(max(1, min(int(retry_after), 300)))
            return 60.0
        if status in (401, 402, 403):
            return 300.0
        if status == 404:
            return 60.0
        if status >= 500:
            return 10.0
    if isinstance(error, ProviderStreamError):
        if error.code in {
            "insufficient_quota",
            "quota_exceeded",
            "billing_hard_limit_reached",
            "usage_limit_reached",
            "authentication_error",
            "invalid_api_key",
            "permission_denied",
            "model_not_found",
        }:
            return 300.0
        return 10.0 if error.retryable else None
    if getattr(error, "code", None) in {
        "insufficient_quota",
        "quota_exceeded",
        "billing_hard_limit_reached",
        "usage_limit_reached",
        "authentication_error",
        "invalid_api_key",
        "permission_denied",
        "model_not_found",
    }:
        return 300.0
    if isinstance(error, (httpx.TransportError, TimeoutError)):
        return 10.0
    return None


def scoped_messages(
    messages: list[dict[str, Any]], scope: str
) -> list[dict[str, Any]]:
    """Keep provider-native signed reasoning only on its originating route."""
    result: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") != "assistant":
            result.append(message)
            continue
        item = message.copy()
        if "reasoning" in item:
            item["reasoning"] = [
                part
                for part in item["reasoning"]
                if part.get("type") == "responses_item"
                or part.get("route_scope") == scope
            ]
        if "tool_calls" in item:
            calls = []
            for call in item["tool_calls"]:
                metadata = call.get("provider_data") or {}
                if (
                    "thoughtSignature" in metadata
                    and metadata.get("route_scope") != scope
                ):
                    call = {
                        **call,
                        "provider_data": {
                            k: v
                            for k, v in metadata.items()
                            if k not in {"thoughtSignature", "route_scope"}
                        },
                    }
                calls.append(call)
            item["tool_calls"] = calls
        result.append(item)
    return result


def record_latency(health: Health, start: float) -> None:
    elapsed = time.monotonic() - start
    health.latency = (
        elapsed
        if health.latency is None
        else health.latency * 0.8 + elapsed * 0.2
    )


async def stream_virtual(
    virtual_channel: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    lookup: Callable[[str], dict[str, Any]],
    resolve_provider: Callable[[str, str], ProviderConfig],
    transport: Callable[..., AsyncGenerator[Any]],
    session: str | None = None,
    **kwargs: Any,
) -> AsyncGenerator[Any]:
    """Dispatch a logical virtual model across its DAG with failover & affinity."""
    value = lookup(virtual_channel)
    tried: set[tuple[str, str]] = set()
    profiles: dict[str, dict[str, Any]] = {str(value["name"]): value}

    def cached_lookup(channel: str) -> dict[str, Any]:
        if channel not in profiles:
            profiles[channel] = lookup(channel)
        return profiles[channel]

    def available(
        node: dict[str, Any],
        target: str,
        path: frozenset[str],
        memo: dict[tuple[str, str], bool],
        now: float,
    ) -> bool:
        key = (str(node["name"]), target)
        if node["name"] in path:
            return False
        if key not in memo:
            memo[key] = any(
                eligible(member, stored, path | {str(node["name"])}, memo, now)
                for member, stored in direct_members(
                    node, target, lookup=cached_lookup
                )
            )
        return memo[key]

    def eligible(
        member: dict[str, Any],
        stored: dict[str, Any],
        path: frozenset[str],
        memo: dict[tuple[str, str], bool],
        now: float,
    ) -> bool:
        key = member_key(member)
        if stored.get("provider") == "virtual":
            return available(stored, key[1], path, memo, now)
        return (
            key not in tried
            and _health.setdefault(key, Health()).cooldown <= now
        )

    async def route(
        node: dict[str, Any], target: str, path: frozenset[str]
    ) -> AsyncGenerator[Any]:
        key = (str(node["name"]), target)
        health = _health.setdefault(key, Health())
        health.active += 1
        started = time.monotonic()
        emitted = False
        try:
            async with aclosing(
                dispatch(node, target, path | {str(node["name"])})
            ) as source:
                async for event in source:
                    if not emitted:
                        record_latency(health, started)
                        emitted = True
                    yield event
        finally:
            health.active -= 1

    async def dispatch(
        node: dict[str, Any], target: str, path: frozenset[str]
    ) -> AsyncGenerator[Any]:
        last_error: Exception | None = None
        exhausted: set[tuple[str, str]] = set()
        while True:
            memo: dict[tuple[str, str], bool] = {}
            now = time.monotonic()
            candidates: list[dict[str, Any]] = []
            children: dict[tuple[str, str], dict[str, Any]] = {}
            for member, stored in direct_members(
                node, target, lookup=cached_lookup
            ):
                key = member_key(member)
                if key not in exhausted and eligible(
                    member, stored, path, memo, now
                ):
                    candidates.append(member)
                    children[key] = stored
                    _health.setdefault(key, Health())
            if not candidates:
                raise VirtualUnavailable(
                    "No available member for virtual model " + target
                ) from last_error
            member = choose(node, target, candidates, session)
            key = member_key(member)
            exhausted.add(key)
            stored = children[key]
            nested = stored.get("provider") == "virtual"
            emitted = False
            try:
                if nested:
                    source = route(stored, key[1], path)
                else:
                    tried.add(key)
                    source = stream_physical(key)
                async with aclosing(source):
                    async for event in source:
                        emitted = True
                        yield event
                if node.get("session_affinity", True) and session is not None:
                    affinity_key = (str(node["name"]), target, session)
                    _affinity[affinity_key] = key
                    _affinity.move_to_end(affinity_key)
                    while len(_affinity) > _MAX_AFFINITY_ENTRIES:
                        _affinity.popitem(last=False)
                return
            except VirtualUnavailable as exc:
                if emitted:
                    raise
                last_error = exc

    async def stream_physical(
        key: tuple[str, str],
    ) -> AsyncGenerator[Any]:
        health = _health[key]
        try:
            actual = resolve_provider(key[0], key[1])
        except ValueError as exc:
            health.cooldown = time.monotonic() + 60.0
            raise VirtualUnavailable(
                "Unavailable physical model " + key[1]
            ) from exc
        scope = provider_scope(actual)
        prepared = scoped_messages(messages, scope)
        emitted = False
        start = time.monotonic()
        health.active += 1
        try:
            async with aclosing(
                transport(actual, prepared, **kwargs)
            ) as source:
                async for event in source:
                    if not emitted:
                        record_latency(health, start)
                        emitted = True
                    if isinstance(event, ModelUsage):
                        event = replace(event, channel=key[0], model=key[1])
                    elif (
                        (
                            isinstance(event, ModelThought)
                            and event.kind != "responses_item"
                        )
                        or isinstance(event, ModelToolCall)
                        and (event.provider_data or {}).get("thoughtSignature")
                    ):
                        event = replace(
                            event,
                            provider_data={
                                **(event.provider_data or {}),
                                "route_scope": scope,
                            },
                        )
                    yield event
        except Exception as exc:
            delay = cooldown_for(exc)
            if delay is not None:
                health.cooldown = time.monotonic() + delay
            if emitted or delay is None:
                raise
            raise VirtualUnavailable(
                "Unavailable physical model " + key[1]
            ) from exc
        finally:
            health.active -= 1

    async with aclosing(route(value, model, frozenset())) as source:
        async for event in source:
            yield event
