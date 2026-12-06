from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from workgate_control.control.executor_transport import ExecutorTransport
from workgate_control.control.http.app import build_http_app
from workgate_control.control.http.executor_routes import executor_routes
from workgate_control.control.runtime import build_control_runtime
from workgate_control.control.state import ControlState, ExecutorTrustRecord
from workgate_core.config.settings import Settings
from workgate_core.persistence import FileStateStore
from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.errors import ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    ExecutorHelloRequest,
    ExecutorResult,
    ExecutorRuntimeSummary,
)
from workgate_protocol.protocol.ids import new_command_id, new_executor_id
from workgate_protocol.protocol.pairing import PairApprovalRequest, PairDecision


def _transport(tmp_path: Path) -> tuple[ExecutorTransport, str, str]:
    state = ControlState(FileStateStore(lambda: tmp_path / "state"))
    state.start()
    executor_id = new_executor_id()
    credential = new_executor_credential()
    state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )
    transport = ExecutorTransport(
        state,
        max_pending_commands=2,
        heartbeat_interval_s=10,
        offline_after_s=30,
        poll_timeout_s=1,
    )
    transport.start()
    return transport, executor_id, credential


def _hello_payload() -> dict[str, object]:
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        default_workdir="/workspace",
        sessions=(),
        shells=(),
        jobs=(),
    ).model_dump(mode="json")


def test_executor_routes_use_executor_bearer_and_stable_errors(
    tmp_path: Path,
) -> None:
    transport, _, credential = _transport(tmp_path)
    client = TestClient(Starlette(routes=executor_routes(transport)))

    missing = client.post("/executor/v1/hello", json=_hello_payload())
    assert missing.status_code == 401
    assert (
        missing.json()["error"]["code"]
        == ProtocolErrorCode.UNAUTHORIZED_EXECUTOR
    )

    headers = {"Authorization": f"Bearer {credential}"}
    hello = client.post(
        "/executor/v1/hello", json=_hello_payload(), headers=headers
    )
    assert hello.status_code == 200
    assert hello.json() == {
        "heartbeat_interval_s": 10,
        "offline_after_s": 30,
        "poll_timeout_s": 1,
        "required_workgate_version": __version__,
        "runtime_update_required": False,
    }
    assert (
        client.post("/executor/v1/heartbeat", headers=headers).status_code
        == 204
    )
    stale = _hello_payload()
    stale_runtime = stale["runtime"]
    assert isinstance(stale_runtime, dict)
    stale_runtime["workgate_version"] = "0.0.0"
    assert (
        client.post(
            "/executor/v1/hello", json=stale, headers=headers
        ).status_code
        == 200
    )
    hint = client.post("/executor/v1/heartbeat", headers=headers)
    assert hint.status_code == 200
    assert hint.json() == {"required_workgate_version": __version__}

    unknown = client.post(
        "/executor/v1/result",
        headers=headers,
        json=ExecutorResult(
            id=new_command_id(), ok=True, result="late"
        ).model_dump(mode="json"),
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == ProtocolErrorCode.UNKNOWN_COMMAND

    malformed = client.post(
        "/executor/v1/result", headers=headers, content=b"not-json"
    )
    assert malformed.status_code == 422
    assert "not-json" not in malformed.text


def test_heartbeat_rechecks_version_after_control_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport, _, credential = _transport(tmp_path)
    client = TestClient(Starlette(routes=executor_routes(transport)))
    headers = {"Authorization": f"Bearer {credential}"}

    # The new hint must not be available through an unauthenticated request.
    assert client.post("/executor/v1/heartbeat").status_code == 401
    assert (
        client.post(
            "/executor/v1/hello", json=_hello_payload(), headers=headers
        ).status_code
        == 200
    )
    assert (
        client.post("/executor/v1/heartbeat", headers=headers).status_code
        == 204
    )

    monkeypatch.setattr(
        "workgate_control.control.executor_transport.__version__",
        "next-release",
    )
    hint = client.post("/executor/v1/heartbeat", headers=headers)
    assert hint.status_code == 200
    assert hint.json() == {"required_workgate_version": "next-release"}

    # The signal is advisory: only a new authenticated hello can update the
    # remembered runtime. Repeating a stale hello cannot bypass version fencing.
    stale = client.post(
        "/executor/v1/hello", json=_hello_payload(), headers=headers
    )
    assert stale.json()["runtime_update_required"] is True
    assert (
        client.post("/executor/v1/heartbeat", headers=headers).status_code
        == 200
    )

    updated = _hello_payload()
    runtime = updated["runtime"]
    assert isinstance(runtime, dict)
    runtime["workgate_version"] = "next-release"
    current = client.post("/executor/v1/hello", json=updated, headers=headers)
    assert current.status_code == 200
    assert current.json()["runtime_update_required"] is False
    assert (
        client.post("/executor/v1/heartbeat", headers=headers).status_code
        == 204
    )


@pytest.mark.asyncio
async def test_rest_owner_oauth_middleware_bypasses_executor_routes(
    tmp_path: Path,
) -> None:
    settings = Settings(
        default_workdir=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        auth_mode="oauth",
    )
    runtime = build_control_runtime(settings)
    runtime.control_state.start()
    runtime.executor_transport.start()
    credential = new_executor_credential()
    runtime.control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=new_executor_id(),
            name="executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )
    app = build_http_app(runtime=runtime)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://control.test",
        ) as client:
            response = await client.post(
                "/executor/v1/heartbeat",
                headers={"Authorization": f"Bearer {credential}"},
            )
        assert response.status_code == 200
        assert response.json() == {"required_workgate_version": __version__}
    finally:
        await runtime.executor_pairing.aclose()
        await runtime.executor_transport.aclose()
        runtime.control_state.close()


@pytest.mark.asyncio
async def test_pairing_routes_are_public_and_validation_clears_delivery(
    tmp_path: Path,
) -> None:
    settings = Settings(
        default_workdir=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        auth_mode="oauth",
        base_url="https://control.test",
    )
    runtime = build_control_runtime(settings)
    runtime.control_state.start()
    runtime.executor_transport.start()
    app = build_http_app(runtime=runtime)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://control.test",
        ) as client:
            started = await client.post(
                "/executor/v1/pair/start",
                json={
                    "requested_name": "laptop",
                    "metadata": {"hostname": "host-a", "platform": "linux"},
                },
            )
            assert started.status_code == 200
            payload = started.json()
            assert payload["verification_uri"] == "https://control.test/pair"

            pending = await client.post(
                "/executor/v1/pair/poll",
                json={"device_code": payload["device_code"]},
            )
            assert pending.status_code == 202
            assert pending.json()["error"]["code"] == "pairing_pending"

            second = await client.post(
                "/executor/v1/pair/start",
                json={"requested_name": "approved-laptop", "metadata": {}},
            )
            assert second.status_code == 200
            approved_payload = second.json()
            approved = await runtime.executor_pairing.decide(
                PairApprovalRequest(
                    user_code=approved_payload["user_code"],
                    decision=PairDecision.APPROVE,
                    name="laptop",
                )
            )
            assert approved.executor_id is not None

            delivered = await client.post(
                "/executor/v1/pair/poll",
                json={"device_code": approved_payload["device_code"]},
            )
            assert delivered.status_code == 200
            credential = delivered.json()["credential"]

            validated = await client.post(
                "/executor/v1/validate",
                json={},
                headers={"Authorization": f"Bearer {credential}"},
            )
            assert validated.status_code == 204
            assert not await runtime.executor_transport.is_online(
                str(approved.executor_id)
            )
            assert (
                await runtime.executor_transport.inventory(
                    str(approved.executor_id)
                )
                is None
            )

            gone = await client.post(
                "/executor/v1/pair/poll",
                json={"device_code": approved_payload["device_code"]},
            )
            assert gone.status_code == 410
            assert gone.json()["error"]["code"] == "pairing_expired"
    finally:
        await runtime.executor_pairing.aclose()
        await runtime.executor_transport.aclose()
        runtime.control_state.close()
