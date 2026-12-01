"""Tests for virtual model channel DAG routing, load balancing, and failover (#485)."""

import httpx
import pytest

from workgate.hosted_chat.model_oauth import ReauthorizationRequired
from workgate.hosted_chat.provider_common import (
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    provider_scope,
)
from workgate.hosted_chat.virtual_channels import (
    Health,
    VirtualUnavailable,
    _health,
    choose,
    context_windows,
    cooldown_for,
    physical_members,
    record_latency,
    reset_virtual_state,
    scoped_messages,
    stream_virtual,
)


def _profiles() -> dict[str, dict]:
    return {
        "p1": {
            "name": "p1",
            "provider": "openai",
            "models": ["m1"],
            "model_contexts": {"m1": 128000},
        },
        "p2": {
            "name": "p2",
            "provider": "anthropic",
            "models": ["m2"],
            "model_contexts": {"m2": 64000},
        },
        "sub": {
            "name": "sub",
            "provider": "virtual",
            "strategy": "priority",
            "models": ["sub-m"],
            "routes": {
                "sub-m": [
                    {"channel": "p2", "model": "m2", "weight": 1},
                    {
                        "channel": "top",
                        "model": "logical",
                        "weight": 1,
                    },  # cycle
                ]
            },
        },
        "top": {
            "name": "top",
            "provider": "virtual",
            "strategy": "priority",
            "models": ["logical"],
            "routes": {
                "logical": [
                    {"channel": "p1", "model": "m1", "weight": 2},
                    {"channel": "sub", "model": "sub-m", "weight": 1},
                    {"channel": "missing", "model": "x", "weight": 1},
                ]
            },
        },
    }


def _http_err(
    status: int, headers: dict[str, str] | None = None
) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.invalid/v1/chat")
    resp = httpx.Response(status, request=req, headers=headers or {})
    return httpx.HTTPStatusError("err", request=req, response=resp)


def test_dag_physical_members_context_windows_and_strategies() -> None:
    reset_virtual_state()
    profs = _profiles()
    lookup = profs.__getitem__

    leaves = physical_members(profs["top"], "logical", lookup=lookup)
    assert [(m["channel"], m["model"]) for m, _ in leaves] == [
        ("p1", "m1"),
        ("p2", "m2"),
    ]
    assert context_windows(profs["top"], lookup=lookup) == {"logical": 64000}

    cands = [
        {"channel": "p1", "model": "m1", "weight": 2},
        {"channel": "p2", "model": "m2", "weight": 1},
    ]
    assert (
        choose({"name": "v", "strategy": "priority"}, "m", cands)["channel"]
        == "p1"
    )

    rr = [
        choose({"name": "vrr", "strategy": "round_robin"}, "m", cands)[
            "channel"
        ]
        for _ in range(3)
    ]
    assert rr == ["p1", "p2", "p1"]

    wrr = [
        choose(
            {"name": "vwrr", "strategy": "weighted_round_robin"}, "m", cands
        )["channel"]
        for _ in range(3)
    ]
    assert wrr == ["p1", "p1", "p2"]

    _health[("p1", "m1")] = Health(active=3, latency=0.5)
    _health[("p2", "m2")] = Health(active=1, latency=None)
    assert (
        choose({"name": "vlc", "strategy": "least_connections"}, "m", cands)[
            "channel"
        ]
        == "p2"
    )
    assert (
        choose({"name": "vll", "strategy": "least_latency"}, "m", cands)[
            "channel"
        ]
        == "p2"
    )
    record_latency(_health[("p2", "m2")], 0.0)
    record_latency(_health[("p2", "m2")], 0.0)
    assert _health[("p2", "m2")].latency is not None


def test_cooldown_for_and_scoped_messages() -> None:
    assert cooldown_for(ReauthorizationRequired("reauth")) == 300.0
    assert cooldown_for(_http_err(429, {"Retry-After": "12"})) == 12.0
    assert cooldown_for(_http_err(429)) == 60.0
    assert cooldown_for(_http_err(401)) == 300.0
    assert cooldown_for(_http_err(404)) == 60.0
    assert cooldown_for(_http_err(503)) == 10.0
    assert cooldown_for(_http_err(400)) is None
    assert (
        cooldown_for(
            type("StreamErr", (RuntimeError,), {"code": "quota_exceeded"})(
                "limit"
            )
        )
        == 300.0
    )
    assert cooldown_for(TimeoutError("slow")) == 10.0
    assert cooldown_for(ValueError("bad")) is None

    msgs = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "reasoning": [
                {"type": "responses_item", "id": "r1"},
                {"type": "thinking", "route_scope": "scope-a"},
                {"type": "thinking", "route_scope": "scope-b"},
            ],
            "tool_calls": [
                {
                    "id": "c1",
                    "provider_data": {
                        "thoughtSignature": "sig-foreign",
                        "route_scope": "scope-b",
                        "keep": True,
                    },
                },
                {
                    "id": "c2",
                    "provider_data": {
                        "thoughtSignature": "sig-same",
                        "route_scope": "scope-a",
                    },
                },
            ],
        },
    ]
    scoped = scoped_messages(msgs, "scope-a")
    assert len(scoped[1]["reasoning"]) == 2
    assert "thoughtSignature" not in scoped[1]["tool_calls"][0]["provider_data"]
    assert scoped[1]["tool_calls"][0]["provider_data"]["keep"] is True
    assert (
        scoped[1]["tool_calls"][1]["provider_data"]["thoughtSignature"]
        == "sig-same"
    )


@pytest.mark.asyncio
async def test_stream_virtual_failover_affinity_and_exhaustion() -> None:
    reset_virtual_state()
    profs = _profiles()
    calls: list[tuple[str, str]] = []

    def resolve(ch: str, mod: str) -> ProviderConfig:
        return ProviderConfig(
            provider=profs[ch]["provider"],
            model=mod,
            url=f"https://{ch}.invalid/v1",
            token="tok",
            channel=ch,
        )

    async def transport(cfg: ProviderConfig, _messages: list[dict], **_kwargs):
        calls.append((cfg.channel or "", cfg.model))
        if cfg.channel == "p1":
            raise _http_err(429)
        yield ModelThought("thinking", text="hmm")
        yield ModelToolCall(
            "tc1", "echo", {}, provider_data={"thoughtSignature": "sig1"}
        )
        yield "hello"
        yield ModelUsage(cfg.provider, 10, 5)

    events = [
        ev
        async for ev in stream_virtual(
            "top",
            "logical",
            [{"role": "user", "content": "hi"}],
            lookup=profs.__getitem__,
            resolve_provider=resolve,
            transport=transport,
            session="sess-1",
        )
    ]
    assert calls == [("p1", "m1"), ("p2", "m2")]
    p2_scope = provider_scope(resolve("p2", "m2"))
    assert events[0].provider_data["route_scope"] == p2_scope
    assert events[1].provider_data["route_scope"] == p2_scope
    assert events[2] == "hello"
    assert events[3].channel == "p2" and events[3].model == "m2"

    # Session affinity routes directly to p2 on next call while p1 is cooled down.
    calls.clear()
    events2 = [
        ev
        async for ev in stream_virtual(
            "top",
            "logical",
            [{"role": "user", "content": "again"}],
            lookup=profs.__getitem__,
            resolve_provider=resolve,
            transport=transport,
            session="sess-1",
        )
    ]
    assert calls == [("p2", "m2")]
    assert events2[2] == "hello"

    # When all physical leaves fail with cooldown, VirtualUnavailable is raised.
    async def fail_all(_cfg: ProviderConfig, _messages: list[dict], **_kwargs):
        raise _http_err(503)
        yield  # pragma: no cover

    with pytest.raises(VirtualUnavailable):
        async for _ in stream_virtual(
            "top",
            "logical",
            [{"role": "user", "content": "fail"}],
            lookup=profs.__getitem__,
            resolve_provider=resolve,
            transport=fail_all,
            session="sess-1",
        ):
            pass
