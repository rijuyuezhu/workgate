import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from workgate_control.control.executor_transport import (
    ExecutorTransport,
    ExecutorTransportError,
)
from workgate_control.control.sessions import ControlSessionCoordinator
from workgate_control.control.state import (
    ControlSessionRecord,
    ControlState,
    ExecutorTrustRecord,
)
from workgate_core.persistence import FileStateStore
from workgate_core.version import __version__
from workgate_protocol.errors import (
    BrowserUnavailableError,
    GuiUnavailableError,
)
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.errors import ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    EXECUTOR_CAPABILITY_BROWSER,
    EXECUTOR_CAPABILITY_GUI,
    EXECUTOR_CAPABILITY_SESSIONS,
    ExecutorHelloRequest,
    ExecutorResult,
    ExecutorRuntimeSummary,
    SessionInventorySummary,
)
from workgate_protocol.protocol.ids import (
    new_command_id,
    new_executor_id,
    new_session_id,
    new_task_id,
)


def _state(tmp_path: Path) -> ControlState:
    state = ControlState(FileStateStore(lambda: tmp_path / "state"))
    state.start()
    return state


def _trust(state: ControlState, executor_id: str) -> None:
    credential = new_executor_credential()
    state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )


def _hello(
    *sessions: tuple[str, str],
    capabilities: tuple[str, ...] = (EXECUTOR_CAPABILITY_SESSIONS,),
) -> ExecutorHelloRequest:
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        capabilities=capabilities,
        default_workdir="/workspace",
        sessions=tuple(
            SessionInventorySummary(session_id=session_id, workdir=workdir)
            for session_id, workdir in sessions
        ),
        shells=(),
        jobs=(),
    )


def _ok(result: Any) -> ExecutorResult:
    return ExecutorResult(id=new_command_id(), ok=True, result=result)


class FakeTransport:
    def __init__(self) -> None:
        self.online: set[str] = set()
        self.hellos: dict[str, ExecutorHelloRequest] = {}
        self.calls: list[tuple[str, str, dict[str, Any], str | None]] = []
        self.call_impl: (
            Callable[
                [str, str, dict[str, Any], str | None, float | None],
                Awaitable[ExecutorResult],
            ]
            | None
        ) = None

    async def is_online(self, executor_id: str) -> bool:
        return executor_id in self.online

    async def inventory(self, executor_id: str):
        return self.hellos.get(executor_id)

    async def command_status(self, executor_id: str) -> tuple[int, int, int]:
        del executor_id
        return (0, 0, 64)

    async def call(
        self,
        executor_id: str,
        op: str,
        args=None,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
    ) -> ExecutorResult:
        payload = dict(args or {})
        self.calls.append((executor_id, op, payload, session_id))
        if self.call_impl is not None:
            return await self.call_impl(
                executor_id, op, payload, session_id, timeout_s
            )
        return _ok({"session_id": session_id, "workdir": "/workspace/project"})


def _coordinator(state, transport, **kwargs):
    """Low-level Session-only fixture: stub the semantic Task admission seam."""

    def attach(record):
        linked = record.model_copy(
            update={"task_id": new_task_id(), "task_created": True}
        )
        state.put_session(linked)
        return linked

    return ControlSessionCoordinator(
        state,
        transport,
        implicit_task_creator=attach,
        implicit_task_discarder=lambda task_id: None,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_start_persists_creating_before_executor_call(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    async def observe(_executor_id, _op, _args, session_id, _timeout):
        assert session_id is not None
        assert state.snapshot_sessions()[session_id].status == "creating"
        return _ok({"session_id": session_id, "workdir": "/workspace/project"})

    transport.call_impl = observe
    result = await coordinator.start_session(workdir="project")

    assert isinstance(result, dict)
    session_id = str(result["session_id"])
    record = state.snapshot_sessions()[session_id]
    assert record.executor_id == executor_id
    assert record.status == "active"
    assert record.workdir == "/workspace/project"


@pytest.mark.asyncio
async def test_start_allows_executor_default_workdir(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    result = await coordinator.start_session()

    assert isinstance(result, dict)
    session_id = str(result["session_id"])
    record = state.snapshot_sessions()[session_id]
    assert record.workdir == "/workspace/project"
    assert transport.calls[-1][2]["workdir"] is None


@pytest.mark.asyncio
async def test_start_requires_exactly_one_eligible_executor(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    transport = FakeTransport()
    for _ in range(2):
        executor_id = new_executor_id()
        _trust(state, executor_id)
        transport.online.add(executor_id)
        transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="exactly one eligible executor"):
        await coordinator.start_session(workdir="project")


@pytest.mark.asyncio
async def test_queued_create_timeout_removes_checkpoint(tmp_path: Path) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    async def queued_timeout(*_args):
        exc = TimeoutError("queued")
        exc._workgate_executor_delivery_state = "queued"  # type: ignore[attr-defined]
        raise exc

    transport.call_impl = queued_timeout
    with pytest.raises(TimeoutError):
        await coordinator.start_session(workdir="project")
    assert state.snapshot_sessions() == {}


@pytest.mark.asyncio
async def test_offered_create_timeout_uses_positive_lookup_without_replay(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]
    create_session_id: str | None = None

    async def offered_then_lookup(
        _executor_id, op, _args, session_id, _timeout
    ):
        nonlocal create_session_id
        if op == "session.create":
            create_session_id = session_id
            exc = TimeoutError("offered")
            exc._workgate_executor_delivery_state = "offered"  # type: ignore[attr-defined]
            raise exc
        assert op == "session.lookup"
        assert session_id == create_session_id
        return _ok({"session_id": session_id, "workdir": "/workspace/project"})

    transport.call_impl = offered_then_lookup
    with pytest.raises(TimeoutError):
        await coordinator.start_session(workdir="project")

    assert create_session_id is not None
    record = state.snapshot_sessions()[create_session_id]
    assert record.status == "active"
    assert [call[1] for call in transport.calls] == [
        "session.create",
        "session.lookup",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["revoke", "replace"])
async def test_offered_create_interrupted_by_trust_change_keeps_checkpoint(
    tmp_path: Path,
    interrupt: str,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    credential = new_executor_credential()
    trust = ExecutorTrustRecord(
        executor_id=executor_id,
        name="executor",
        credential_verifier=executor_credential_verifier(credential),
        created_at=1,
    )
    state.put_executor(trust)
    transport = ExecutorTransport(state, max_pending_commands=4)
    transport.start()
    await transport.hello(credential, _hello())
    coordinator = _coordinator(state, transport)

    start = asyncio.create_task(coordinator.start_session(workdir="project"))
    command = await transport.poll(credential)
    assert command is not None
    assert command.op == "session.create"
    session_id = str(command.session_id)
    assert state.snapshot_sessions()[session_id].status == "creating"

    if interrupt == "revoke":
        await transport.revoke_executor(executor_id, revoked_at=2)
    else:
        replacement = new_executor_credential()
        await transport.replace_executor(
            trust.model_copy(
                update={
                    "credential_verifier": executor_credential_verifier(
                        replacement
                    )
                }
            )
        )

    with pytest.raises(ExecutorTransportError):
        await start
    assert state.snapshot_sessions()[session_id].status == "creating"
    await coordinator.aclose()
    await transport.aclose()


@pytest.mark.asyncio
async def test_hello_reconciles_creating_and_terminating_with_derived_missing(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    creating = new_session_id()
    active = new_session_id()
    terminating = new_session_id()
    for session_id, status in (
        (creating, "creating"),
        (active, "active"),
        (terminating, "terminating"),
    ):
        state.put_session(
            ControlSessionRecord(
                session_id=session_id,
                executor_id=executor_id,
                workdir=("/workspace/old" if status == "active" else None),
                label=None,
                status=status,  # type: ignore[arg-type]
                created_at=1,
                updated_at=1,
            )
        )
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((creating, "/workspace/project"))
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    await coordinator.reconcile_hello(executor_id)

    sessions = state.snapshot_sessions()
    assert sessions[creating].status == "active"
    assert sessions[creating].workdir == "/workspace/project"
    assert sessions[active].status == "active"
    assert (
        await coordinator.session_availability(active) == "missing_on_executor"
    )
    assert sessions[terminating].status == "ended"

    state.close()
    restarted = _state(tmp_path)
    assert restarted.snapshot_sessions()[active].status == "active"


@pytest.mark.asyncio
async def test_complete_hello_reaps_only_old_absent_creating_session(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    _trust(state, executor_id)
    old, fresh = new_session_id(), new_session_id()
    implicit_task = new_task_id()
    for session_id, updated_at in ((old, 1), (fresh, 19_999)):
        state.put_session(
            ControlSessionRecord(
                session_id=session_id,
                executor_id=executor_id,
                task_id=implicit_task if session_id == old else None,
                task_created=session_id == old,
                status="creating",
                created_at=1,
                updated_at=updated_at,
            )
        )
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()

    async def terminate(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.terminate" and session_id == old
        assert state.snapshot_sessions()[old].status == "terminating"
        return _ok({"session_id": old, "absent": True})

    transport.call_impl = terminate
    coordinator = _coordinator(state, transport, clock=lambda: 20_000.0)
    await coordinator.reconcile_hello(executor_id)
    # Repeated authenticated Hello must not cause multiple finalizations.
    await coordinator.reconcile_hello(executor_id)
    await asyncio.gather(*tuple(coordinator._reconcile_tasks))
    assert state.snapshot_sessions()[old].status == "ended"
    assert state.snapshot_sessions()[old].executor_absence_confirmed is True
    assert state.snapshot_sessions()[old].task_id == implicit_task
    assert state.snapshot_sessions()[old].task_created is True
    assert state.snapshot_sessions()[fresh].status == "creating"
    assert [call[1:] for call in transport.calls] == [
        ("session.terminate", {}, old)
    ]


@pytest.mark.asyncio
async def test_stale_creating_recovered_after_hello_is_not_terminated(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(
        ControlSessionRecord(
            session_id=session_id,
            executor_id=executor_id,
            status="creating",
            created_at=1,
            updated_at=1,
        )
    )
    transport = FakeTransport()
    transport.hellos[executor_id] = _hello()
    coordinator = _coordinator(state, transport, clock=lambda: 20_000.0)
    await coordinator.reconcile_hello(executor_id)
    # The original start may have returned successfully while the cleanup task
    # was waiting for this Session's admission lock.
    state.update_session(
        session_id,
        status="active",
        workdir="/workspace/recovered",
        updated_at=20_000,
    )
    await asyncio.gather(*tuple(coordinator._reconcile_tasks))
    assert state.snapshot_sessions()[session_id].status == "active"
    assert transport.calls == []


@pytest.mark.asyncio
async def test_stale_creating_cleanup_requires_complete_inventory_and_absence_receipt(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(
        ControlSessionRecord(
            session_id=session_id,
            executor_id=executor_id,
            status="creating",
            created_at=1,
            updated_at=1,
        )
    )
    transport = FakeTransport()
    transport.hellos[executor_id] = _hello(capabilities=())
    coordinator = _coordinator(state, transport, clock=lambda: 20_000.0)
    await coordinator.reconcile_hello(executor_id)
    assert state.snapshot_sessions()[session_id].status == "creating"
    assert transport.calls == []

    async def unconfirmed(_executor_id, op, _args, _session_id, _timeout):
        assert op == "session.terminate"
        return _ok({"session_id": session_id, "absent": False})

    transport.call_impl = unconfirmed
    transport.hellos[executor_id] = _hello()
    await coordinator.reconcile_hello(executor_id)
    await asyncio.gather(*tuple(coordinator._reconcile_tasks))
    assert state.snapshot_sessions()[session_id].status == "terminating"
    assert (
        state.snapshot_sessions()[session_id].executor_absence_confirmed
        is False
    )
    # Only a subsequent complete authenticated inventory can finalize it.
    await coordinator.reconcile_hello(executor_id)
    assert state.snapshot_sessions()[session_id].status == "ended"
    assert (
        state.snapshot_sessions()[session_id].executor_absence_confirmed is True
    )


@pytest.mark.asyncio
async def test_hello_merges_activity_monotonically(tmp_path: Path) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        capabilities=(EXECUTOR_CAPABILITY_SESSIONS,),
        default_workdir="/workspace",
        sessions=(
            SessionInventorySummary(
                session_id=session_id,
                workdir="/workspace/project",
                last_active_at=123.0,
            ),
        ),
        shells=(),
        jobs=(),
    )
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    await coordinator.reconcile_hello(executor_id)
    (
        availability,
        last_active_at,
    ) = await coordinator.session_activity_projection(session_id)
    assert availability == "available"
    assert last_active_at == 123.0

    coordinator.observe_session_activity(session_id, observed_at=20_000.0)
    await coordinator.reconcile_hello(executor_id)
    (
        availability,
        last_active_at,
    ) = await coordinator.session_activity_projection(session_id)
    assert availability == "available"
    assert last_active_at == 20_000.0

    transport.hellos[executor_id] = transport.hellos[executor_id].model_copy(
        update={
            "sessions": (
                SessionInventorySummary(
                    session_id=session_id,
                    workdir="/workspace/project",
                    last_active_at=30_000.0,
                ),
            )
        }
    )
    await coordinator.reconcile_hello(executor_id)
    (
        availability,
        last_active_at,
    ) = await coordinator.session_activity_projection(session_id)
    assert availability == "available"
    assert last_active_at == 30_000.0
    assert transport.calls == []


@pytest.mark.asyncio
async def test_newer_hello_repairs_activity_after_offered_command_abandon(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    credential = new_executor_credential()
    state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )
    state.put_session(_active_record(executor_id, session_id))
    transport = ExecutorTransport(state, max_pending_commands=4)
    transport.start()
    coordinator = _coordinator(state, transport)
    initial_hello = ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        capabilities=(EXECUTOR_CAPABILITY_SESSIONS,),
        default_workdir="/workspace",
        sessions=(
            SessionInventorySummary(
                session_id=session_id,
                workdir="/workspace/project",
                last_active_at=1_000.0,
            ),
        ),
        shells=(),
        jobs=(),
    )
    try:
        await transport.hello(credential, initial_hello)
        coordinator.observe_session_activity(session_id, observed_at=1_000.0)

        caller = asyncio.create_task(
            transport.call(
                executor_id,
                "files.read",
                {"path": "ignored"},
                session_id=session_id,
            )
        )
        await asyncio.sleep(0)
        command = await transport.poll(credential)
        assert command is not None
        assert command.session_id == session_id

        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        with pytest.raises(ExecutorTransportError) as caught:
            await transport.submit_result(
                credential,
                ExecutorResult(id=command.id, ok=True, result={}),
            )
        assert caught.value.error.code is ProtocolErrorCode.UNKNOWN_COMMAND

        await transport.hello(
            credential,
            initial_hello.model_copy(
                update={
                    "sessions": (
                        SessionInventorySummary(
                            session_id=session_id,
                            workdir="/workspace/project",
                            last_active_at=20_000.0,
                        ),
                    )
                }
            ),
        )
        await coordinator.reconcile_hello(executor_id)
        (
            availability,
            last_active_at,
        ) = await coordinator.session_activity_projection(session_id)
        assert availability == "available"
        assert last_active_at == 20_000.0
    finally:
        await coordinator.aclose()
        await transport.aclose()


@pytest.mark.asyncio
async def test_transport_uncertainty_does_not_refresh_activity(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(executor_id)

    async def fail_transport(_executor_id, _op, _args, _session_id, _timeout):
        raise RuntimeError("transport down")

    transport.call_impl = fail_transport
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]
    coordinator.observe_session_activity(session_id, observed_at=10.0)

    with pytest.raises(RuntimeError, match="transport down"):
        await coordinator.call_session_tool(
            "read", {"session_id": session_id, "path": "missing.txt"}
        )

    (
        availability,
        last_active_at,
    ) = await coordinator.session_activity_projection(session_id)
    assert availability == "available"
    assert last_active_at == 10.0


@pytest.mark.asyncio
async def test_browser_tools_require_bound_executor_capability(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((session_id, "/workspace/project"))
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    with pytest.raises(
        BrowserUnavailableError, match="browser automation is unavailable"
    ):
        await coordinator.call_session_tool(
            "browser_snapshot",
            {
                "session_id": session_id,
                "browser_session_id": "browser_test_session",
            },
        )
    assert transport.calls == []

    transport.hellos[executor_id] = _hello(
        (session_id, "/workspace/project"),
        capabilities=(
            EXECUTOR_CAPABILITY_SESSIONS,
            EXECUTOR_CAPABILITY_BROWSER,
        ),
    )
    await coordinator.call_session_tool(
        "browser_snapshot",
        {
            "session_id": session_id,
            "browser_session_id": "browser_test_session",
        },
    )
    assert transport.calls[-1][1] == "browser_snapshot"


@pytest.mark.asyncio
async def test_gui_tools_require_bound_executor_capability(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((session_id, "/workspace/project"))
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    with pytest.raises(
        GuiUnavailableError, match="GUI automation is unavailable"
    ):
        await coordinator.call_session_tool(
            "gui_list", {"session_id": session_id}
        )
    assert transport.calls == []

    transport.hellos[executor_id] = _hello(
        (session_id, "/workspace/project"),
        capabilities=(EXECUTOR_CAPABILITY_SESSIONS, EXECUTOR_CAPABILITY_GUI),
    )
    await coordinator.call_session_tool("gui_list", {"session_id": session_id})
    assert transport.calls[-1][0] == executor_id
    assert transport.calls[-1][1] == "gui_list"
    assert transport.calls[-1][3] == session_id


@pytest.mark.asyncio
async def test_hello_reports_orphan_and_cross_executor_session_diagnostics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    other_executor_id = new_executor_id()
    _trust(state, executor_id)
    _trust(state, other_executor_id)
    orphan = new_session_id()
    misbound = new_session_id()
    state.put_session(_active_record(other_executor_id, misbound))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello(
        (orphan, "/workspace/orphan"),
        (misbound, "/workspace/misbound"),
    )
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    with caplog.at_level("WARNING", logger="workgate_control.control.sessions"):
        await coordinator.reconcile_hello(executor_id)

    assert f"reported orphan session {orphan} unknown to control" in caplog.text
    assert (
        f"reported session {misbound} bound to executor {other_executor_id}"
        in caplog.text
    )
    assert orphan not in state.snapshot_sessions()
    assert state.snapshot_sessions()[misbound].executor_id == other_executor_id


@pytest.mark.asyncio
async def test_end_persists_terminating_before_command(tmp_path: Path) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(
        ControlSessionRecord(
            session_id=session_id,
            executor_id=executor_id,
            workdir="/workspace/project",
            label=None,
            status="active",
            created_at=1,
            updated_at=1,
        )
    )
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((session_id, "/workspace/project"))
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]

    async def observe(_executor_id, op, _args, observed_session_id, _timeout):
        assert op == "session.terminate"
        assert observed_session_id == session_id
        assert state.snapshot_sessions()[session_id].status == "terminating"
        return _ok({"session_id": session_id, "absent": True})

    transport.call_impl = observe
    result = await coordinator.end_session(session_id)

    assert result["ended"] is True
    assert state.snapshot_sessions()[session_id].status == "ended"


def _active_record(executor_id: str, session_id: str) -> ControlSessionRecord:
    return ControlSessionRecord(
        session_id=session_id,
        executor_id=executor_id,
        workdir="/workspace/project",
        label=None,
        status="active",
        created_at=1,
        updated_at=1,
    )


@pytest.mark.parametrize(
    ("agent_session_retention_s", "now"),
    ((10, 100.0), (0, 20_000.0)),
)
@pytest.mark.asyncio
async def test_start_reaps_stale_creating_session_through_desired_absence(
    tmp_path: Path,
    agent_session_retention_s: int,
    now: float,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(
        ControlSessionRecord(
            session_id=existing,
            executor_id=executor_id,
            workdir=None,
            label=None,
            status="creating",
            created_at=1,
            updated_at=1,
        )
    )
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()

    async def execute(_executor_id, op, _args, session_id, _timeout):
        if op == "session.terminate":
            assert session_id == existing
            assert state.snapshot_sessions()[existing].status == "terminating"
            return _ok({"session_id": existing, "absent": True})
        assert op == "session.create"
        return _ok({"session_id": session_id, "workdir": "/workspace/new"})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        agent_session_retention_s=agent_session_retention_s,
        clock=lambda: now,
    )

    created = await coordinator.start_session(workdir="new")

    assert isinstance(created, dict)
    assert state.snapshot_sessions()[existing].status == "ended"
    assert (
        state.snapshot_sessions()[str(created["session_id"])].status == "active"
    )
    assert [call[1] for call in transport.calls] == [
        "session.terminate",
        "session.create",
    ]


@pytest.mark.asyncio
async def test_start_reaps_expired_session_through_confirmed_absence(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((existing, "/workspace/project"))

    async def execute(_executor_id, op, _args, session_id, _timeout):
        if op == "session.lookup":
            assert session_id == existing
            return _ok(
                {
                    "session_id": existing,
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": False,
                    "has_active_jobs": False,
                }
            )
        if op == "session.terminate":
            assert state.snapshot_sessions()[existing].status == "terminating"
            return _ok({"session_id": existing, "absent": True})
        assert op == "session.create"
        return _ok({"session_id": session_id, "workdir": "/workspace/new"})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )

    created = await coordinator.start_session(workdir="new")

    assert isinstance(created, dict)
    assert state.snapshot_sessions()[existing].status == "ended"
    assert (
        state.snapshot_sessions()[str(created["session_id"])].status == "active"
    )
    assert [call[1] for call in transport.calls] == [
        "session.lookup",
        "session.terminate",
        "session.create",
    ]


@pytest.mark.asyncio
async def test_explicit_cleanup_lookup_confirms_missing_availability(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((existing, "/workspace/project"))

    async def execute(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.lookup"
        assert session_id == existing
        return _ok(None)

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )

    with pytest.raises(RuntimeError, match="execution session limit reached"):
        await coordinator.start_session(workdir="new")

    assert [call[1] for call in transport.calls] == ["session.lookup"]
    assert (
        await coordinator.session_availability(existing)
        == "missing_on_executor"
    )
    assert state.snapshot_sessions()[existing].status == "active"


@pytest.mark.asyncio
async def test_missing_observation_reaps_after_retention_without_durable_state(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello()
    clock = {"now": 100.0}

    async def execute(_executor_id, op, _args, session_id, _timeout):
        if op == "session.terminate":
            assert session_id == existing
            assert state.snapshot_sessions()[existing].status == "terminating"
            return _ok({"session_id": existing, "absent": True})
        assert op == "session.create"
        return _ok({"session_id": session_id, "workdir": "/workspace/new"})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        agent_session_retention_s=10,
        clock=lambda: clock["now"],
    )

    await coordinator.reconcile_hello(executor_id)
    assert (
        await coordinator.session_availability(existing)
        == "missing_on_executor"
    )
    assert state.snapshot_sessions()[existing].status == "active"

    clock["now"] = 105.0
    await coordinator.reconcile_hello(executor_id)
    clock["now"] = 109.0
    with pytest.raises(RuntimeError, match="execution session limit reached"):
        await coordinator.start_session(workdir="new")
    assert transport.calls == []
    assert state.snapshot_sessions()[existing].status == "active"

    clock["now"] = 111.0
    created = await coordinator.start_session(workdir="new")

    assert isinstance(created, dict)
    assert state.snapshot_sessions()[existing].status == "ended"
    assert (
        state.snapshot_sessions()[str(created["session_id"])].status == "active"
    )
    assert [call[1] for call in transport.calls] == [
        "session.terminate",
        "session.create",
    ]


@pytest.mark.asyncio
async def test_overflow_does_not_reap_session_with_owned_resources(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((existing, "/workspace/project"))

    async def lookup(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.lookup"
        assert session_id == existing
        return _ok(
            {
                "session_id": existing,
                "workdir": "/workspace/project",
                "last_active_at": 1.0,
                "has_persistent_shells": True,
                "has_active_jobs": False,
            }
        )

    transport.call_impl = lookup
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        clock=lambda: 20_000.0,
    )

    with pytest.raises(RuntimeError, match="execution session limit reached"):
        await coordinator.start_session(workdir="new")

    assert state.snapshot_sessions()[existing].status == "active"
    assert [call[1] for call in transport.calls] == ["session.lookup"]


@pytest.mark.asyncio
async def test_overflow_revalidates_activity_before_termination(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((existing, "/workspace/project"))
    lookups = 0

    async def lookup(_executor_id, op, _args, session_id, _timeout):
        nonlocal lookups
        assert op == "session.lookup"
        assert session_id == existing
        lookups += 1
        return _ok(
            {
                "session_id": existing,
                "workdir": "/workspace/project",
                "last_active_at": 1.0 if lookups == 1 else 19_999.0,
                "has_persistent_shells": False,
                "has_active_jobs": False,
            }
        )

    transport.call_impl = lookup
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        clock=lambda: 20_000.0,
    )

    with pytest.raises(RuntimeError, match="execution session limit reached"):
        await coordinator.start_session(workdir="new")

    assert lookups == 2
    assert state.snapshot_sessions()[existing].status == "active"
    assert all(call[1] != "session.terminate" for call in transport.calls)


@pytest.mark.asyncio
async def test_overflow_respects_control_managed_resource_hook(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    existing = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, existing))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((existing, "/workspace/project"))

    async def lookup(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.lookup"
        assert session_id == existing
        return _ok(
            {
                "session_id": existing,
                "workdir": "/workspace/project",
                "last_active_at": 1.0,
                "has_persistent_shells": False,
                "has_active_jobs": False,
            }
        )

    async def blocked(session_id: str) -> bool:
        assert session_id == existing
        return True

    async def no_cleanup(_session_id: str) -> list[str]:
        return []

    transport.call_impl = lookup
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=1,
        clock=lambda: 20_000.0,
    )
    coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=blocked,
        before_terminate=no_cleanup,
    )

    with pytest.raises(RuntimeError, match="execution session limit reached"):
        await coordinator.start_session(workdir="new")

    assert state.snapshot_sessions()[existing].status == "active"
    assert [call[1] for call in transport.calls] == ["session.lookup"]


@pytest.mark.asyncio
async def test_end_stops_control_resources_after_terminating(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor_id = new_executor_id()
    session_id = new_session_id()
    _trust(state, executor_id)
    state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(executor_id)
    transport.hellos[executor_id] = _hello((session_id, "/workspace/project"))
    cleanup_observations: list[str] = []

    async def not_blocked(_session_id: str) -> bool:
        return False

    async def stop_control_resources(observed_session_id: str) -> list[str]:
        assert observed_session_id == session_id
        cleanup_observations.append(
            state.snapshot_sessions()[session_id].status
        )
        return ["managed-copy"]

    async def terminate(_executor_id, op, _args, observed_session_id, _timeout):
        assert op == "session.terminate"
        assert observed_session_id == session_id
        assert state.snapshot_sessions()[session_id].status == "terminating"
        return _ok(
            {
                "session_id": session_id,
                "absent": True,
                "stopped_jobs": ["executor-job"],
                "stopped_shells": [],
            }
        )

    transport.call_impl = terminate
    coordinator = _coordinator(state, transport)  # type: ignore[arg-type]
    coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=not_blocked,
        before_terminate=stop_control_resources,
    )

    ended = await coordinator.end_session(session_id)

    assert cleanup_observations == ["terminating"]
    assert ended["stopped_jobs"] == ["managed-copy", "executor-job"]
    assert state.snapshot_sessions()[session_id].status == "ended"


@pytest.mark.asyncio
async def test_unlimited_admission_accepts_over_256_durable_sessions(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    for _ in range(260):
        session_id = new_session_id()
        state.put_session(
            ControlSessionRecord(
                session_id=session_id,
                executor_id=executor,
                status="creating",
                created_at=1,
                updated_at=1,
            )
        )
    transport = FakeTransport()
    transport.online.add(executor)
    transport.hellos[executor] = _hello()
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=3600,
        clock=lambda: 5.0,
    )
    assert coordinator.session_capacity() == (260, None, True)
    created = await coordinator.start_session(workdir="new")
    assert isinstance(created, dict)
    assert coordinator.session_capacity() == (261, None, True)
    assert [call[1] for call in transport.calls] == ["session.create"]


@pytest.mark.asyncio
async def test_explicit_session_cap_preserves_blocking_and_shows_control_setting(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    for _ in range(2):
        session_id = new_session_id()
        state.put_session(
            ControlSessionRecord(
                session_id=session_id,
                executor_id=executor,
                status="creating",
                created_at=1,
                updated_at=1,
            )
        )
    transport = FakeTransport()
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=2,
        clock=lambda: 2.0,
    )
    assert coordinator.session_capacity() == (2, 2, False)
    with pytest.raises(RuntimeError, match="2/2 .*max_agent_sessions.*null"):
        await coordinator.start_session()
    assert not transport.calls


@pytest.mark.asyncio
async def test_periodic_unlimited_retention_protects_busy_and_offline_sessions(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    online, offline = new_executor_id(), new_executor_id()
    _trust(state, online)
    _trust(state, offline)
    old_idle, old_busy, unknown = (new_session_id() for _ in range(3))
    for executor_id, session_id in (
        (online, old_idle),
        (online, old_busy),
        (offline, unknown),
    ):
        state.put_session(_active_record(executor_id, session_id))
    transport = FakeTransport()
    transport.online.add(online)
    transport.hellos[online] = _hello(
        (old_idle, "/workspace/project"), (old_busy, "/workspace/project")
    )

    async def execute(_executor_id, op, _args, session_id, _timeout):
        if op == "session.lookup":
            return _ok(
                {
                    "session_id": session_id,
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": session_id == old_busy,
                    "has_active_jobs": False,
                }
            )
        assert op == "session.terminate" and session_id == old_idle
        return _ok({"session_id": session_id, "absent": True})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    await coordinator.reap_expired_sessions()
    records = state.snapshot_sessions()
    assert records[old_idle].status == "ended"
    assert records[old_busy].status == "active"
    assert records[unknown].status == "active"
    assert [call[1] for call in transport.calls].count("session.terminate") == 1


@pytest.mark.asyncio
async def test_retention_preview_classifies_live_resources_without_ending_sessions(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    online, offline = new_executor_id(), new_executor_id()
    _trust(state, online)
    _trust(state, offline)
    ids = {
        name: new_session_id()
        for name in (
            "eligible",
            "shell",
            "job",
            "copy",
            "fresh",
            "unknown",
            "missing",
            "mismatch",
            "offline",
            "recent",
        )
    }
    for name, session_id in ids.items():
        executor = offline if name == "offline" else online
        record = _active_record(executor, session_id)
        if name == "recent":
            record = record.model_copy(
                update={"created_at": 95.0, "updated_at": 95.0}
            )
        state.put_session(record)
    before = state.snapshot_sessions()
    transport = FakeTransport()
    transport.online.add(online)

    async def lookup(_executor, op, _args, session_id, _timeout):
        assert op == "session.lookup"
        if session_id == ids["missing"]:
            return _ok(None)
        if session_id == ids["mismatch"]:
            return _ok(
                {
                    "session_id": new_session_id(),
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": False,
                    "has_active_jobs": False,
                }
            )
        return _ok(
            {
                "session_id": session_id,
                "workdir": "/workspace/project",
                "last_active_at": None
                if session_id == ids["unknown"]
                else (99.0 if session_id == ids["fresh"] else 1.0),
                "has_persistent_shells": session_id == ids["shell"],
                "has_active_jobs": session_id == ids["job"],
            }
        )

    transport.call_impl = lookup
    coordinator = _coordinator(
        state, transport, agent_session_retention_s=10, clock=lambda: 100.0
    )  # type: ignore[arg-type]

    async def blocked(session_id: str) -> bool:
        return session_id == ids["copy"]

    async def fail_if_terminated(_session_id: str) -> list[str]:
        pytest.fail("read-only preview must never terminate work")

    coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=blocked, before_terminate=fail_if_terminated
    )
    page = await coordinator.retention_preview(limit=32)
    reasons = {
        name: next(
            row["reason"]
            for row in page["rows"]
            if row["session_id"] == str(session_id)
        )
        for name, session_id in ids.items()
        if name != "recent"
    }
    assert reasons == {
        "eligible": "eligible_at_check",
        "shell": "persistent_shell_active",
        "job": "executor_job_active",
        "copy": "control_job_active",
        "fresh": "recent_activity",
        "unknown": "activity_unknown",
        "missing": "unconfirmed",
        "mismatch": "unconfirmed",
        "offline": "executor_offline",
    }
    assert page["status_counts"]["active"] == 10
    assert page["too_new_count"] == 1
    assert page["age_candidate_count"] == 9
    assert page["next_offset"] is None
    assert sum(row["eligible"] for row in page["rows"]) == 1
    # Offline and Control-managed copy Sessions do not incur Executor lookups.
    assert len(transport.calls) == 7
    assert all(call[1] == "session.lookup" for call in transport.calls)
    assert state.snapshot_sessions() == before
    first = await coordinator.retention_preview(
        limit=2, offset=0, executor_id=online
    )
    second = await coordinator.retention_preview(
        limit=2, offset=2, executor_id=online
    )
    assert first["next_offset"] == 2
    assert (
        len({row["session_id"] for row in first["rows"] + second["rows"]}) == 4
    )
    assert first["age_candidate_count"] == 8


@pytest.mark.asyncio
async def test_retention_preview_limits_concurrent_executor_checks(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    ids = [new_session_id() for _ in range(12)]
    for session_id in ids:
        state.put_session(_active_record(executor, session_id))
    transport = FakeTransport()
    transport.online.add(executor)
    in_flight = 0
    max_in_flight = 0

    async def lookup(_executor, op, _args, session_id, _timeout):
        nonlocal in_flight, max_in_flight
        assert op == "session.lookup" and session_id in ids
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return _ok(
            {
                "session_id": session_id,
                "workdir": "/workspace/project",
                "last_active_at": 1.0,
                "has_persistent_shells": False,
                "has_active_jobs": False,
            }
        )

    transport.call_impl = lookup
    coordinator = _coordinator(
        state, transport, agent_session_retention_s=10, clock=lambda: 100.0
    )  # type: ignore[arg-type]
    preview = await coordinator.retention_preview(limit=12)
    assert len(preview["rows"]) == 12
    assert max_in_flight == 4
    assert all(row["eligible"] for row in preview["rows"])
    assert all(
        row.status == "active" for row in state.snapshot_sessions().values()
    )


@pytest.mark.asyncio
async def test_retention_preview_disabled_or_invalid_is_read_only(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session_id = new_session_id()
    state.put_session(_active_record(executor, session_id))
    transport = FakeTransport()
    coordinator = _coordinator(
        state, transport, agent_session_retention_s=0, clock=lambda: 100.0
    )  # type: ignore[arg-type]
    preview = await coordinator.retention_preview()
    assert preview["retention_s"] == 0
    assert preview["cutoff"] is None
    assert preview["age_candidate_count"] == 0
    assert preview["too_new_count"] == 0
    assert preview["rows"] == []
    assert not transport.calls
    with pytest.raises(ValueError, match="pagination"):
        await coordinator.retention_preview(limit=33)
    with pytest.raises(ValueError, match="pagination"):
        await coordinator.retention_preview(offset=-1)
    with pytest.raises(ValueError, match="unknown executor"):
        await coordinator.retention_preview(executor_id=new_executor_id())


@pytest.mark.asyncio
async def test_retention_cleanup_revalidates_preview_and_preserves_task(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor, session_id, task_id = (
        new_executor_id(),
        new_session_id(),
        new_task_id(),
    )
    _trust(state, executor)
    state.put_session(
        _active_record(executor, session_id).model_copy(
            update={"task_id": task_id}
        )
    )
    transport = FakeTransport()
    transport.online.add(executor)

    async def execute(_executor, op, _args, requested, _timeout):
        assert requested == session_id
        if op == "session.lookup":
            return _ok(
                {
                    "session_id": session_id,
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": False,
                    "has_active_jobs": False,
                }
            )
        assert op == "session.terminate"
        assert state.snapshot_sessions()[session_id].status == "terminating"
        return _ok({"session_id": session_id, "absent": True})

    transport.call_impl = execute
    coordinator = _coordinator(
        state, transport, agent_session_retention_s=10, clock=lambda: 100.0
    )  # type: ignore[arg-type]
    preview = await coordinator.retention_preview()
    assert len(preview["rows"]) == 1
    eligible = preview["rows"][0]
    assert eligible["reason"] == "eligible_at_check"
    result = await coordinator.cleanup_retained_session(
        session_id, expected_last_active_at=eligible["last_active_at"]
    )
    assert result == {
        "session_id": str(session_id),
        "executor_id": str(executor),
        "task_id": str(task_id),
        "ended": True,
        "reason": "ended",
    }
    assert state.snapshot_sessions()[session_id].status == "ended"
    assert state.snapshot_sessions()[session_id].task_id == task_id
    assert state.snapshot_sessions()[session_id].executor_absence_confirmed
    assert [call[1] for call in transport.calls] == [
        "session.lookup",
        "session.lookup",
        "session.terminate",
    ]
    second = await coordinator.cleanup_retained_session(
        session_id, expected_last_active_at=eligible["last_active_at"]
    )
    assert second["reason"] == "not_active"
    assert len(transport.calls) == 3


@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        ("recently_created", "too_new"),
        ("disabled", "retention_disabled"),
        ("ended", "not_active"),
        ("offline", "ineligible_or_changed"),
        ("control_job", "ineligible_or_changed"),
        ("shell", "ineligible_or_changed"),
        ("job", "ineligible_or_changed"),
        ("activity_unknown", "ineligible_or_changed"),
        ("recent_activity", "ineligible_or_changed"),
        ("activity_changed", "ineligible_or_changed"),
        ("mismatched_lookup", "ineligible_or_changed"),
        ("session_missing", "ineligible_or_changed"),
        ("cached_missing", "ineligible_or_changed"),
    ],
)
@pytest.mark.asyncio
async def test_retention_cleanup_skips_unsafe_session(
    tmp_path: Path, condition: str, reason: str
) -> None:
    state = _state(tmp_path)
    executor, session_id = new_executor_id(), new_session_id()
    _trust(state, executor)
    record = _active_record(executor, session_id)
    if condition == "recently_created":
        record = record.model_copy(
            update={"created_at": 95.0, "updated_at": 95.0}
        )
    elif condition == "ended":
        record = record.model_copy(update={"status": "ended"})
    state.put_session(record)
    transport = FakeTransport()
    if condition != "offline":
        transport.online.add(executor)

    async def execute(_executor, op, _args, requested, _timeout):
        assert requested == session_id
        assert op == "session.lookup", "unsafe session must never terminate"
        if condition == "session_missing" or condition == "cached_missing":
            return _ok(None)
        return _ok(
            {
                "session_id": new_session_id()
                if condition == "mismatched_lookup"
                else session_id,
                "workdir": "/workspace/project",
                "last_active_at": (
                    None
                    if condition == "activity_unknown"
                    else 99.0
                    if condition == "recent_activity"
                    else 2.0
                    if condition == "activity_changed"
                    else 1.0
                ),
                "has_persistent_shells": condition == "shell",
                "has_active_jobs": condition == "job",
            }
        )

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,
        agent_session_retention_s=0 if condition == "disabled" else 10,
        clock=lambda: 100.0,
    )  # type: ignore[arg-type]
    if condition == "cached_missing":
        coordinator._missing_by_executor[str(executor)] = {str(session_id): 1.0}

    async def blocked(_session_id: str) -> bool:
        return condition == "control_job"

    async def stop(_session_id: str) -> list[str]:
        pytest.fail("unsafe Session must never be terminated")

    coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=blocked, before_terminate=stop
    )
    result = await coordinator.cleanup_retained_session(
        str(session_id), expected_last_active_at=1.0
    )
    assert not result["ended"]
    assert result["reason"] == reason
    assert state.snapshot_sessions()[str(session_id)].status == record.status
    assert all(call[1] == "session.lookup" for call in transport.calls)
    if condition in {
        "recently_created",
        "disabled",
        "ended",
        "offline",
        "control_job",
    }:
        assert not transport.calls


@pytest.mark.asyncio
async def test_retention_sweep_is_bounded_and_rotates_without_starvation(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    for _ in range(65):
        session_id = new_session_id()
        state.put_session(_active_record(executor, session_id))
    transport = FakeTransport()
    transport.online.add(executor)

    async def execute(_executor_id, op, _args, session_id, _timeout):
        if op == "session.lookup":
            return _ok(
                {
                    "session_id": session_id,
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": False,
                    "has_active_jobs": False,
                }
            )
        assert op == "session.terminate"
        return _ok({"session_id": session_id, "absent": True})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    await coordinator.reap_expired_sessions()
    assert sum(call[1] == "session.terminate" for call in transport.calls) == 32
    for _ in range(3):
        await coordinator.reap_expired_sessions()
    assert sum(call[1] == "session.terminate" for call in transport.calls) == 65
    assert all(r.status == "ended" for r in state.snapshot_sessions().values())


@pytest.mark.asyncio
async def test_retention_sweep_skips_recent_sessions_without_spending_lookup_budget(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    recent = [new_session_id() for _ in range(70)]
    for session_id in recent:
        state.put_session(
            _active_record(executor, session_id).model_copy(
                update={"created_at": 95.0}
            )
        )
    expired = new_session_id()
    state.put_session(_active_record(executor, expired))
    transport = FakeTransport()
    transport.online.add(executor)

    async def execute(_executor_id, op, _args, session_id, _timeout):
        assert session_id == expired
        if op == "session.lookup":
            return _ok(
                {
                    "session_id": session_id,
                    "workdir": "/workspace/project",
                    "last_active_at": 1.0,
                    "has_persistent_shells": False,
                    "has_active_jobs": False,
                }
            )
        assert op == "session.terminate"
        return _ok({"session_id": session_id, "absent": True})

    transport.call_impl = execute
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[expired].status == "ended"
    assert all(
        state.snapshot_sessions()[item].status == "active" for item in recent
    )
    assert [call[1] for call in transport.calls] == [
        "session.lookup",
        "session.terminate",
    ]


@pytest.mark.asyncio
async def test_periodic_cleanup_does_not_end_ambiguous_creating_sessions(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session_id = new_session_id()
    state.put_session(
        ControlSessionRecord(
            session_id=session_id,
            executor_id=executor,
            status="creating",
            created_at=1,
            updated_at=1,
        )
    )
    transport = FakeTransport()
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[session_id].status == "creating"
    assert not transport.calls


@pytest.mark.asyncio
async def test_periodic_retention_preserves_control_owned_active_jobs(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session = new_session_id()
    state.put_session(_active_record(executor, session))
    transport = FakeTransport()
    transport.online.add(executor)

    async def lookup(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.lookup" and session_id == session
        return _ok(
            {
                "session_id": session,
                "workdir": "/workspace/project",
                "last_active_at": 1.0,
                "has_persistent_shells": False,
                "has_active_jobs": False,
            }
        )

    async def blocked(session_id: str) -> bool:
        assert session_id == session
        return True

    async def stop(_session_id: str) -> list[str]:
        pytest.fail(
            "Cannot stop jobs belonging to an auto-cleanup-blocked session"
        )

    transport.call_impl = lookup
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=blocked,
        before_terminate=stop,
    )
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[session].status == "active"
    assert not transport.calls


@pytest.mark.asyncio
async def test_periodic_retention_rechecks_a_previously_missing_session(
    tmp_path: Path,
) -> None:
    """A stale missing hint must not terminate a recovered Executor session."""
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session = new_session_id()
    state.put_session(_active_record(executor, session))
    transport = FakeTransport()
    transport.online.add(executor)
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    # Old observation: Executor reported the session missing.
    coordinator._missing_by_executor[executor] = {session: 1.0}

    async def recovered(_executor_id, op, _args, session_id, _timeout):
        assert session_id == session
        if op == "session.lookup":
            return _ok(
                {
                    "session_id": session,
                    "workdir": "/workspace/project",
                    "last_active_at": 99.0,
                    "has_persistent_shells": True,
                    "has_active_jobs": False,
                }
            )
        pytest.fail("recovered Session must not be terminated")

    transport.call_impl = recovered
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[session].status == "active"
    assert [call[1] for call in transport.calls] == [
        "session.lookup",
        "session.lookup",
    ]


@pytest.mark.asyncio
async def test_periodic_retention_rejects_mismatched_executor_lookup(
    tmp_path: Path,
) -> None:
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session_id = new_session_id()
    state.put_session(_active_record(executor, session_id))
    transport = FakeTransport()
    transport.online.add(executor)

    async def mismatched(_executor, op, _args, requested, _timeout):
        assert op == "session.lookup" and requested == session_id
        return _ok(
            {
                "session_id": new_session_id(),
                "workdir": "/workspace/project",
                "last_active_at": 1.0,
                "has_persistent_shells": False,
                "has_active_jobs": False,
            }
        )

    transport.call_impl = mismatched
    coordinator = _coordinator(
        state, transport, agent_session_retention_s=10, clock=lambda: 100.0
    )  # type: ignore[arg-type]
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[session_id].status == "active"
    assert [call[1] for call in transport.calls] == ["session.lookup"]


@pytest.mark.asyncio
async def test_periodic_retention_keeps_sessions_still_missing_on_executor(
    tmp_path: Path,
) -> None:
    """A missing response is not proof that remote teardown is safe."""
    state = _state(tmp_path)
    executor = new_executor_id()
    _trust(state, executor)
    session = new_session_id()
    state.put_session(_active_record(executor, session))
    transport = FakeTransport()
    transport.online.add(executor)
    coordinator = _coordinator(
        state,
        transport,  # type: ignore[arg-type]
        max_agent_sessions=None,
        agent_session_retention_s=10,
        clock=lambda: 100.0,
    )
    coordinator._missing_by_executor[executor] = {session: 1.0}

    async def still_missing(_executor_id, op, _args, session_id, _timeout):
        assert op == "session.lookup" and session_id == session
        return _ok(None)

    transport.call_impl = still_missing
    await coordinator.reap_expired_sessions()
    assert state.snapshot_sessions()[session].status == "active"
    assert [call[1] for call in transport.calls] == ["session.lookup"]
