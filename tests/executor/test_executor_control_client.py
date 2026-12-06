from collections.abc import Callable

import httpx
import pytest

from workgate_core.version import __version__
from workgate_executor.executor.control_client import (
    ExecutorControlClient,
    ExecutorControlError,
)
from workgate_executor.executor.profile import ExecutorProfile
from workgate_protocol.protocol.credentials import new_executor_credential
from workgate_protocol.protocol.errors import ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    EXECUTOR_HEARTBEAT_PATH,
    EXECUTOR_HELLO_PATH,
    EXECUTOR_POLL_PATH,
    EXECUTOR_RESULT_PATH,
    EXECUTOR_VALIDATE_PATH,
    ExecutorHelloRequest,
    ExecutorResult,
    ExecutorRuntimeSummary,
)
from workgate_protocol.protocol.ids import new_command_id, new_executor_id


def _profile() -> ExecutorProfile:
    return ExecutorProfile(
        control_url="https://control.example",
        executor_id=new_executor_id(),
        credential=new_executor_credential(),
    )


def _hello() -> ExecutorHelloRequest:
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        default_workdir="/workspace",
        sessions=(),
        shells=(),
        jobs=(),
    )


def _client(
    profile: ExecutorProfile,
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[ExecutorControlClient, httpx.AsyncClient]:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(
        base_url=profile.control_url,
        headers={"Authorization": f"Bearer {profile.credential}"},
        transport=transport,
    )
    return ExecutorControlClient(profile, client=http), http


def test_executor_control_client_uses_env_proxy_only_for_https(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructor_args: list[dict[str, object]] = []

    class FakeHttpClient:
        async def aclose(self) -> None:
            return None

    def fake_async_client(**kwargs: object) -> FakeHttpClient:
        constructor_args.append(kwargs)
        return FakeHttpClient()

    monkeypatch.setattr(
        "workgate_executor.executor.control_client.httpx.AsyncClient",
        fake_async_client,
    )

    loopback = ExecutorProfile(
        control_url="http://127.0.0.1:8765",
        executor_id=new_executor_id(),
        credential=new_executor_credential(),
    )
    remote = _profile()
    uppercase_remote = ExecutorProfile(
        control_url="HTTPS://control.example",
        executor_id=new_executor_id(),
        credential=new_executor_credential(),
    )

    ExecutorControlClient(loopback)
    ExecutorControlClient(remote)
    ExecutorControlClient(uppercase_remote)

    assert constructor_args[0]["trust_env"] is False
    assert constructor_args[1]["trust_env"] is True
    assert constructor_args[2]["trust_env"] is True


@pytest.mark.asyncio
async def test_executor_control_client_uses_v2_paths_and_persisted_bearer() -> (
    None
):
    profile = _profile()
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers["authorization"]))
        if request.url.path == EXECUTOR_HELLO_PATH:
            return httpx.Response(
                200,
                json={
                    "heartbeat_interval_s": 10,
                    "offline_after_s": 30,
                    "poll_timeout_s": 25,
                    "required_workgate_version": __version__,
                    "runtime_update_required": False,
                },
            )
        if request.url.path == EXECUTOR_POLL_PATH:
            return httpx.Response(204)
        return httpx.Response(204)

    client, http = _client(profile, handler)
    try:
        await client.validate()
        policy = await client.hello(_hello())
        await client.heartbeat()
        command = await client.poll(timeout_s=policy.poll_timeout_s)
        await client.submit_result(
            ExecutorResult(id=new_command_id(), ok=True, result={"ok": True})
        )
    finally:
        await client.aclose()
        await http.aclose()

    assert command is None
    assert [path for path, _ in seen] == [
        EXECUTOR_VALIDATE_PATH,
        EXECUTOR_HELLO_PATH,
        EXECUTOR_HEARTBEAT_PATH,
        EXECUTOR_POLL_PATH,
        EXECUTOR_RESULT_PATH,
    ]
    assert {auth for _, auth in seen} == {f"Bearer {profile.credential}"}


@pytest.mark.asyncio
async def test_heartbeat_supports_204_and_version_change_hint() -> None:
    profile = _profile()
    status = 204

    def handler(_request: httpx.Request) -> httpx.Response:
        if status == 204:
            return httpx.Response(204)
        if status == 200:
            return httpx.Response(
                200, json={"required_workgate_version": "next-release"}
            )
        return httpx.Response(200, json={"not_a_release": "bad"})

    client, http = _client(profile, handler)
    try:
        assert await client.heartbeat() is None
        status = 200
        hint = await client.heartbeat()
        assert hint is not None
        assert hint.required_workgate_version == "next-release"
        status = 422
        with pytest.raises(
            ExecutorControlError, match="invalid heartbeat response"
        ):
            await client.heartbeat()
    finally:
        await client.aclose()
        await http.aclose()


@pytest.mark.asyncio
async def test_executor_control_client_parses_terminal_protocol_error() -> None:
    profile = _profile()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "error": {
                    "code": "executor_revoked",
                    "message": "executor credential is revoked",
                }
            },
        )

    client, http = _client(profile, handler)
    try:
        with pytest.raises(ExecutorControlError) as caught:
            await client.heartbeat()
    finally:
        await client.aclose()
        await http.aclose()

    assert caught.value.code is ProtocolErrorCode.EXECUTOR_REVOKED
    assert caught.value.requires_owner_action
    assert not caught.value.retryable
    assert profile.credential not in str(caught.value)


@pytest.mark.asyncio
async def test_executor_control_errors_keep_only_fixed_request_kind_and_status() -> (
    None
):
    profile = _profile()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EXECUTOR_POLL_PATH:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": "executor_overloaded",
                        "message": "private server message must not be logged",
                    }
                },
            )
        return httpx.Response(503, json={"detail": "private upstream response"})

    client, http = _client(profile, handler)
    try:
        with pytest.raises(ExecutorControlError) as hello:
            await client.hello(_hello())
        assert (hello.value.request_kind, hello.value.status_code) == (
            "hello",
            503,
        )
        with pytest.raises(ExecutorControlError) as poll:
            await client.poll(timeout_s=1)
        assert (poll.value.request_kind, poll.value.status_code) == (
            "poll",
            429,
        )
        assert poll.value.code is ProtocolErrorCode.EXECUTOR_OVERLOADED
    finally:
        await client.aclose()
        await http.aclose()


@pytest.mark.asyncio
async def test_invalid_successful_control_response_keeps_retryable_semantics() -> (
    None
):
    client, http = _client(
        _profile(), lambda _request: httpx.Response(200, json={"invalid": True})
    )
    try:
        with pytest.raises(ExecutorControlError) as failed:
            await client.hello(_hello())
    finally:
        await client.aclose()
        await http.aclose()
    assert failed.value.request_kind == "hello"
    assert failed.value.status_code is None
    assert failed.value.retryable


@pytest.mark.asyncio
async def test_executor_transport_error_reports_kind_without_sensitive_message() -> (
    None
):
    profile = _profile()

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private bearer-like diagnostic")

    client, http = _client(profile, handler)
    try:
        with pytest.raises(ExecutorControlError) as failed:
            await client.heartbeat()
    finally:
        await client.aclose()
        await http.aclose()
    assert failed.value.request_kind == "heartbeat"
    assert failed.value.status_code is None
    assert failed.value.retryable
    assert "private" not in str(failed.value)


@pytest.mark.asyncio
async def test_executor_control_client_marks_server_error_retryable() -> None:
    profile = _profile()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "temporarily unavailable"})

    client, http = _client(profile, handler)
    try:
        with pytest.raises(ExecutorControlError) as caught:
            await client.heartbeat()
    finally:
        await client.aclose()
        await http.aclose()

    assert caught.value.status_code == 503
    assert caught.value.retryable
    assert not caught.value.requires_owner_action
