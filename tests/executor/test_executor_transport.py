import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path

import pytest

from workgate_control.control.executor_transport import (
    ExecutorTransport,
    ExecutorTransportClosedError,
    ExecutorTransportError,
)
from workgate_control.control.state import ControlState, ExecutorTrustRecord
from workgate_control.control.streams import ControlStreamHub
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
from workgate_protocol.protocol.ids import new_executor_id


@dataclass
class _Clock:
    value: float = 100.0

    def __call__(self) -> float:
        return self.value


def _hello() -> ExecutorHelloRequest:
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        capabilities=("shell",),
        default_workdir="/workspace",
        sessions=(),
        shells=(),
        jobs=(),
    )


def _running_transport(
    tmp_path: Path,
    *,
    max_pending_commands: int = 2,
    clock: _Clock | None = None,
) -> tuple[ExecutorTransport, ControlState, str, str]:
    store = FileStateStore(lambda: tmp_path / "state")
    state = ControlState(store)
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
        max_pending_commands=max_pending_commands,
        heartbeat_interval_s=10,
        offline_after_s=30,
        poll_timeout_s=1,
        clock=clock or _Clock(),
    )
    transport.start()
    return transport, state, executor_id, credential


async def _mark_online(transport: ExecutorTransport, credential: str) -> None:
    response = await transport.hello(credential, _hello())
    assert response.heartbeat_interval_s == 10
    assert response.offline_after_s == 30
    assert response.poll_timeout_s == 1


@pytest.mark.asyncio
async def test_hello_heartbeat_and_presence_are_process_local(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    transport, _, executor_id, credential = _running_transport(
        tmp_path, clock=clock
    )

    assert not await transport.is_online(executor_id)
    assert await transport.inventory(executor_id) is None
    await transport.validate(credential)
    assert not await transport.is_online(executor_id)
    assert await transport.inventory(executor_id) is None
    hint = await transport.heartbeat(credential)
    assert hint is not None
    assert hint.required_workgate_version == __version__
    await _mark_online(transport, credential)
    assert await transport.heartbeat(credential) is None
    assert await transport.is_online(executor_id)
    assert await transport.inventory(executor_id) == _hello()

    clock.value += 29
    assert await transport.is_online(executor_id)
    await transport.heartbeat(credential)
    clock.value += 29
    assert await transport.is_online(executor_id)
    clock.value += 2
    assert not await transport.is_online(executor_id)


@pytest.mark.asyncio
async def test_version_mismatch_is_visible_and_fences_new_work(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    mismatched = _hello().model_copy(
        update={"runtime": ExecutorRuntimeSummary(workgate_version="0.0.0")}
    )

    policy = await transport.hello(credential, mismatched)

    assert policy.required_workgate_version == __version__
    assert policy.runtime_update_required is True
    assert await transport.is_online(executor_id)
    assert await transport.inventory(executor_id) == mismatched
    heartbeat_hint = await transport.heartbeat(credential)
    assert heartbeat_hint is not None
    assert heartbeat_hint.required_workgate_version == __version__

    with pytest.raises(ExecutorTransportError) as call_error:
        await transport.call(executor_id, "shell.run", {"command": "true"})
    assert (
        call_error.value.error.code is ProtocolErrorCode.EXECUTOR_INCOMPATIBLE
    )

    with pytest.raises(ExecutorTransportError) as poll_error:
        await transport.poll(credential)
    assert (
        poll_error.value.error.code is ProtocolErrorCode.EXECUTOR_INCOMPATIBLE
    )


@pytest.mark.asyncio
async def test_version_mismatch_fails_queued_work_but_keeps_offered_result_path(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await transport.hello(credential, _hello())

    queued = asyncio.create_task(
        transport.call(executor_id, "shell.run", {"command": "queued"})
    )
    await asyncio.sleep(0)
    assert await transport.pending_count(executor_id) == 1

    mismatched = _hello().model_copy(
        update={"runtime": ExecutorRuntimeSummary(workgate_version="0.0.0")}
    )
    await transport.hello(credential, mismatched)

    with pytest.raises(ExecutorTransportError) as queued_error:
        await queued
    assert (
        queued_error.value.error.code is ProtocolErrorCode.EXECUTOR_INCOMPATIBLE
    )
    assert queued_error.value.delivery_state == "queued"
    assert await transport.pending_count(executor_id) == 0

    await transport.hello(credential, _hello())
    offered_call = asyncio.create_task(
        transport.call(executor_id, "shell.run", {"command": "offered"})
    )
    await asyncio.sleep(0)
    command = await transport.poll(credential)
    assert command is not None

    await transport.hello(credential, mismatched)
    result = ExecutorResult(id=command.id, ok=True, result={"done": True})
    await transport.submit_result(credential, result)

    assert await offered_call == result
    assert await transport.pending_count(executor_id) == 0


@pytest.mark.asyncio
async def test_offline_call_fails_without_allocating_pending_state(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, _ = _running_transport(tmp_path)

    with pytest.raises(ExecutorTransportError) as caught:
        await transport.call(executor_id, "shell.run", {"command": "true"})

    assert caught.value.error.code is ProtocolErrorCode.EXECUTOR_OFFLINE
    assert await transport.pending_count(executor_id) == 0


@pytest.mark.asyncio
async def test_admission_counts_queued_and_offered_correlations(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(
        tmp_path, max_pending_commands=1
    )
    await _mark_online(transport, credential)

    first = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)
    assert await transport.pending_count(executor_id) == 1

    with pytest.raises(ExecutorTransportError) as caught:
        await transport.call(executor_id, "shell.run")
    assert caught.value.error.code is ProtocolErrorCode.EXECUTOR_OVERLOADED
    assert await transport.pending_count(executor_id) == 1

    command = await transport.poll(credential)
    assert command is not None
    assert await transport.pending_count(executor_id) == 1

    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert await transport.pending_count(executor_id) == 0


@pytest.mark.asyncio
async def test_queued_timeout_removes_command_before_offer(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    with pytest.raises(TimeoutError):
        await transport.call(executor_id, "shell.run", timeout_s=0)

    assert await transport.pending_count(executor_id) == 0
    assert await transport.poll(credential) is None


@pytest.mark.asyncio
async def test_queued_cancellation_removes_command_before_offer(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    caller = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)
    caller.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await caller

    assert await transport.pending_count(executor_id) == 0
    assert await transport.poll(credential) is None


@pytest.mark.asyncio
async def test_offered_command_is_never_requeued_after_caller_abandons(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    caller = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)
    command = await transport.poll(credential)
    assert command is not None

    caller.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await caller

    assert await transport.pending_count(executor_id) == 0
    with pytest.raises(ExecutorTransportError) as caught:
        await transport.submit_result(
            credential, ExecutorResult(id=command.id, ok=True, result="late")
        )
    assert caught.value.error.code is ProtocolErrorCode.UNKNOWN_COMMAND


@pytest.mark.asyncio
async def test_only_one_delivery_poll_may_wait_per_executor(
    tmp_path: Path,
) -> None:
    transport, _, _, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    first_poll = asyncio.create_task(transport.poll(credential))
    await asyncio.sleep(0)

    with pytest.raises(ExecutorTransportError) as caught:
        await transport.poll(credential)
    assert caught.value.error.code is ProtocolErrorCode.EXECUTOR_OVERLOADED

    first_poll.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first_poll


@pytest.mark.asyncio
async def test_fresh_hello_invalidates_stale_delivery_poll(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    stale_poll = asyncio.create_task(transport.poll(credential))
    await asyncio.sleep(0)

    # A reconnect hello must fence the previous connection's still-live poll
    # without requiring a protocol generation or executor instance identity.
    await _mark_online(transport, credential)
    assert await asyncio.wait_for(stale_poll, timeout=0.1) is None

    caller = asyncio.create_task(
        transport.call(executor_id, "shell.run", {"command": "true"})
    )
    await asyncio.sleep(0)
    command = await transport.poll(credential)
    assert command is not None
    assert command.args == {"command": "true"}
    expected = ExecutorResult(id=command.id, ok=True, result={"done": True})
    await transport.submit_result(credential, expected)
    assert await caller == expected


@pytest.mark.asyncio
async def test_result_requires_current_expected_executor_and_live_command(
    tmp_path: Path,
) -> None:
    transport, state, executor_id, credential = _running_transport(tmp_path)
    other_id = new_executor_id()
    other_credential = new_executor_credential()
    state.put_executor(
        ExecutorTrustRecord(
            executor_id=other_id,
            name="other",
            credential_verifier=executor_credential_verifier(other_credential),
            created_at=1,
        )
    )
    await _mark_online(transport, credential)

    caller = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)
    command = await transport.poll(credential)
    assert command is not None

    with pytest.raises(ExecutorTransportError) as wrong_executor:
        await transport.submit_result(
            other_credential, ExecutorResult(id=command.id, ok=True, result=1)
        )
    assert wrong_executor.value.error.code is ProtocolErrorCode.UNKNOWN_COMMAND

    with pytest.raises(ExecutorTransportError) as invalid_bearer:
        await transport.submit_result(
            "not-a-credential", ExecutorResult(id=command.id, ok=True, result=1)
        )
    assert (
        invalid_bearer.value.error.code
        is ProtocolErrorCode.UNAUTHORIZED_EXECUTOR
    )

    expected = ExecutorResult(id=command.id, ok=True, result={"done": True})
    await transport.submit_result(credential, expected)
    assert await caller == expected
    assert await transport.pending_count(executor_id) == 0

    with pytest.raises(ExecutorTransportError) as duplicate:
        await transport.submit_result(credential, expected)
    assert duplicate.value.error.code is ProtocolErrorCode.UNKNOWN_COMMAND


@pytest.mark.asyncio
async def test_revoke_fences_handoff_and_interrupts_pending_call(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)

    caller = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)
    await transport.revoke_executor(executor_id, revoked_at=5)

    with pytest.raises(ExecutorTransportError) as interrupted:
        await caller
    assert interrupted.value.error.code is ProtocolErrorCode.EXECUTOR_REVOKED
    assert await transport.pending_count(executor_id) == 0
    assert not await transport.is_online(executor_id)
    assert await transport.inventory(executor_id) is None

    with pytest.raises(ExecutorTransportError) as heartbeat:
        await transport.heartbeat(credential)
    assert heartbeat.value.error.code is ProtocolErrorCode.EXECUTOR_REVOKED


@pytest.mark.asyncio
async def test_replacement_invalidates_old_bearer_and_live_presence(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, old_credential = _running_transport(tmp_path)
    await _mark_online(transport, old_credential)
    new_credential = new_executor_credential()

    await transport.replace_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="executor",
            credential_verifier=executor_credential_verifier(new_credential),
            created_at=2,
        )
    )

    assert not await transport.is_online(executor_id)
    with pytest.raises(ExecutorTransportError) as old:
        await transport.heartbeat(old_credential)
    assert old.value.error.code is ProtocolErrorCode.UNAUTHORIZED_EXECUTOR

    await _mark_online(transport, new_credential)
    assert await transport.is_online(executor_id)


@pytest.mark.asyncio
async def test_shutdown_interrupts_pending_future_without_durable_replay(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)
    caller = asyncio.create_task(transport.call(executor_id, "shell.run"))
    await asyncio.sleep(0)

    await transport.aclose()

    with pytest.raises(ExecutorTransportClosedError):
        await caller
    assert await transport.pending_count(executor_id) == 0
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        transport.start()


@pytest.mark.asyncio
async def test_revoke_and_replace_notify_executor_invalidation(
    tmp_path: Path,
) -> None:
    transport, state, executor_id, _credential = _running_transport(tmp_path)
    invalidated: list[str] = []

    async def on_invalidated(value: str) -> None:
        invalidated.append(value)

    transport.set_executor_invalidated_callback(on_invalidated)
    await transport.revoke_executor(executor_id, revoked_at=123.0)
    assert invalidated == [executor_id]

    replacement = ExecutorTrustRecord(
        executor_id=executor_id,
        name="executor",
        credential_verifier=executor_credential_verifier(
            new_executor_credential()
        ),
        created_at=2.0,
    )
    await transport.replace_executor(replacement)
    assert invalidated == [executor_id, executor_id]
    assert state.snapshot_executors()[executor_id] == replacement


@pytest.mark.asyncio
async def test_revoke_and_replace_close_executor_stream_hub_slots(
    tmp_path: Path,
) -> None:
    transport, _state, executor_id, _credential = _running_transport(tmp_path)
    hub = ControlStreamHub(max_streams=2, idle_timeout_s=0)
    transport.set_executor_invalidated_callback(hub.close_executor)

    await hub.create(executor_id)
    assert hub.active_count() == 1
    await transport.revoke_executor(executor_id, revoked_at=123.0)
    assert hub.active_count() == 0

    await hub.create(executor_id)
    replacement = ExecutorTrustRecord(
        executor_id=executor_id,
        name="executor",
        credential_verifier=executor_credential_verifier(
            new_executor_credential()
        ),
        created_at=2.0,
    )
    await transport.replace_executor(replacement)
    assert hub.active_count() == 0


@pytest.mark.asyncio
async def test_explicit_queue_timeout_is_separate_from_offered_result_timeout(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)
    call = asyncio.create_task(
        transport.call(
            executor_id, "shell.run", timeout_s=0.2, queue_timeout_s=0.2
        )
    )
    await asyncio.sleep(0.12)
    command = await transport.poll(credential)
    assert command is not None
    await asyncio.sleep(0.12)
    result = ExecutorResult(id=command.id, ok=True, result={"ok": True})
    await transport.submit_result(credential, result)
    assert (
        await call == result
    )  # Combined wait >0.2s, per-phase budgets satisfied.


@pytest.mark.asyncio
async def test_explicit_queue_timeout_abandons_unoffered_work(
    tmp_path: Path,
) -> None:
    transport, _, executor_id, credential = _running_transport(tmp_path)
    await _mark_online(transport, credential)
    with pytest.raises(TimeoutError):
        await transport.call(
            executor_id, "shell.run", timeout_s=10, queue_timeout_s=0.01
        )
    assert await transport.pending_count(executor_id) == 0
    assert await transport.poll(credential) is None


@pytest.mark.asyncio
async def test_executor_lifecycle_logging_separates_queue_and_result_wait(
    tmp_path: Path, caplog
) -> None:
    import logging

    clock = _Clock(value=100)
    transport, _, executor_id, credential = _running_transport(
        tmp_path, clock=clock
    )
    await _mark_online(transport, credential)
    with caplog.at_level(
        logging.DEBUG, logger="workgate_control.control.executor_transport"
    ):
        waiting = asyncio.create_task(transport.call(executor_id, "shell.run"))
        await asyncio.sleep(0)
        clock.value += 3
        command = await transport.poll(credential)
        assert command is not None
        clock.value += 5
        outcome = ExecutorResult(id=command.id, ok=True, result={"ok": True})
        await transport.submit_result(credential, outcome)
        assert await waiting == outcome
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "queue_wait_s=3.000" in messages
    assert "offered_to_result_s=5.000" in messages
    assert "end_to_end_s=8.000" in messages
