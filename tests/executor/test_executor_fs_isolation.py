"""Regression tests for #1444: isolate blocking filesystem I/O from executor heartbeat/poll."""

import asyncio
import contextvars
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import Settings
from workgate_core.version import __version__
from workgate_executor.executor.connection import ExecutorConnection
from workgate_executor.executor.errors import ExecutorOperationFailure
from workgate_executor.executor.fs.files import (
    files_config_from_executor_config,
)
from workgate_executor.executor.fs.files_service import FilesService
from workgate_executor.executor.fs.fs_runner import (
    BlockingFilesystemRunner,
    FilesystemRunnerStats,
)
from workgate_executor.executor.fs.ui_files import UiFilesService
from workgate_executor.executor.search.composition import build_search_service
from workgate_executor.executor.services import build_runtime_services
from workgate_executor.executor.tool_composition import (
    build_executor_tool_dispatcher,
)
from workgate_executor.executor.tool_session.store import ToolSessionStore
from workgate_protocol.protocol.executor import (
    ExecutorCommand,
    ExecutorHeartbeatResponse,
    ExecutorHelloRequest,
    ExecutorHelloResponse,
    ExecutorResult,
    ExecutorRuntimeSummary,
)
from workgate_protocol.protocol.ids import new_command_id, new_session_id


def _make_store(tmp_path: Path) -> tuple[Any, ToolSessionStore, str]:
    workdir = tmp_path / "work"
    workdir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    settings = Settings(default_workdir=workdir, state_dir=state_dir)
    config = resolve_executor_config(settings)
    services = build_runtime_services(config)
    store = services.tool_session_store
    session_id = new_session_id()
    store.create_session(session_id=session_id, workdir=workdir)
    return config, store, session_id


class _HeartbeatTrackingClient:
    """Minimal fake control client that feeds commands and records heartbeats/results."""

    def __init__(self, commands: list[ExecutorCommand]) -> None:
        self._queue: asyncio.Queue[ExecutorCommand] = asyncio.Queue()
        for command in commands:
            self._queue.put_nowait(command)
        self.heartbeats: int = 0
        self.polls: int = 0
        self.results: dict[str, ExecutorResult] = {}
        self.all_done = asyncio.Event()
        self._expected = len(commands)

    async def hello(
        self, message: ExecutorHelloRequest
    ) -> ExecutorHelloResponse:
        del message
        return ExecutorHelloResponse(
            heartbeat_interval_s=1,
            offline_after_s=10,
            poll_timeout_s=1,
            required_workgate_version=__version__,
            runtime_update_required=False,
        )

    async def heartbeat(self) -> ExecutorHeartbeatResponse:
        self.heartbeats += 1
        return ExecutorHeartbeatResponse(
            required_workgate_version=__version__,
        )

    async def poll(self, *, timeout_s: float) -> ExecutorCommand | None:
        self.polls += 1
        try:
            return await asyncio.wait_for(
                self._queue.get(), timeout=min(timeout_s, 0.05)
            )
        except TimeoutError:
            return None

    async def submit_result(self, result: ExecutorResult) -> None:
        self.results[result.id] = result
        if len(self.results) >= self._expected:
            self.all_done.set()

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_blocking_fs_runner_bounds_stuck_workers_and_recovers() -> None:
    runner = BlockingFilesystemRunner(max_workers=2, timeout_s=0.08)
    started_1 = threading.Event()
    started_2 = threading.Event()
    release = threading.Event()

    def _stall(started: threading.Event) -> str:
        started.set()
        release.wait(timeout=5.0)
        return "unblocked"

    try:
        with pytest.raises(ExecutorOperationFailure) as exc1:
            await runner.run(_stall, started_1, op="stall_1")
        assert exc1.value.code == "filesystem_timeout"
        assert started_1.is_set()

        # First worker is stuck, second slot still serves healthy work.
        assert await runner.run(lambda: "healthy", op="healthy_1") == "healthy"
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=2, in_flight=1, stuck=1
        )

        # Saturate the second worker too.
        with pytest.raises(ExecutorOperationFailure) as exc2:
            await runner.run(_stall, started_2, op="stall_2")
        assert exc2.value.code == "filesystem_timeout"
        assert started_2.is_set()
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=2, in_flight=2, stuck=2
        )

        # A third call must fail fast with filesystem_busy rather than accumulating threads.
        t0 = time.monotonic()
        with pytest.raises(ExecutorOperationFailure) as exc3:
            await runner.run(lambda: "never", op="saturated")
        elapsed = time.monotonic() - t0
        assert exc3.value.code == "filesystem_busy"
        assert elapsed < 0.05
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=2, in_flight=2, stuck=2
        )

        # Release the stalled syscalls and verify automatic slot recovery.
        release.set()
        deadline = time.monotonic() + 2.0
        while runner.stats().in_flight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=2, in_flight=0, stuck=0
        )
        assert (
            await runner.run(lambda: "recovered", op="after_recovery")
            == "recovered"
        )
    finally:
        release.set()
        runner.close()


@pytest.mark.asyncio
async def test_stalled_directory_read_does_not_starve_heartbeat_or_healthy_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, session_id = _make_store(tmp_path)
    workdir = config.default_workdir
    stalled_dir = workdir / "stalled_fuse"
    stalled_dir.mkdir()
    healthy_dir = workdir / "healthy_local"
    healthy_dir.mkdir()
    (healthy_dir / "ok.txt").write_text("hello\n", encoding="utf-8")

    fs_runner = BlockingFilesystemRunner(max_workers=2, timeout_s=1.2)
    dispatcher = build_executor_tool_dispatcher(
        config, store, fs_runner=fs_runner
    )

    entered_stall = threading.Event()
    release_stall = threading.Event()
    real_rglob = Path.rglob

    def _patched_rglob(
        self: Path, pattern: str, *args: Any, **kwargs: Any
    ) -> Any:
        if self == stalled_dir:
            entered_stall.set()
            release_stall.wait(timeout=5.0)
        return real_rglob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", _patched_rglob)

    stalled_cmd = ExecutorCommand(
        id=new_command_id(),
        op="list_files",
        session_id=session_id,
        args={"path": "stalled_fuse", "recursive": True},
    )
    healthy_cmd = ExecutorCommand(
        id=new_command_id(),
        op="list_files",
        session_id=session_id,
        args={"path": "healthy_local", "recursive": False},
    )
    client = _HeartbeatTrackingClient([stalled_cmd, healthy_cmd])

    async def _execute(command: ExecutorCommand) -> Any:
        args = dict(command.args)
        if command.session_id is not None:
            args.setdefault("session_id", command.session_id)
        return await dispatcher.execute(command.op, args)

    connection = ExecutorConnection(
        client,
        hello_factory=lambda: ExecutorHelloRequest(
            runtime=ExecutorRuntimeSummary(workgate_version="test"),
            default_workdir=str(workdir),
            sessions=(),
            shells=(),
            jobs=(),
        ),
        execute=_execute,
        max_concurrent_commands=4,
    )

    try:
        connection.start()
        # Wait until the stalled directory traversal is actually blocked in the worker.
        deadline = time.monotonic() + 3.0
        while not entered_stall.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert entered_stall.is_set()

        # While the stalled command is blocked, healthy local listing finishes immediately
        # and polling/heartbeats continue running on the event loop.
        polls_before = client.polls
        heartbeats_before = client.heartbeats
        deadline = time.monotonic() + 3.0
        while (
            healthy_cmd.id not in client.results and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.01)
        assert healthy_cmd.id in client.results
        assert client.results[healthy_cmd.id].ok is True

        # Wait for the stalled command to fail cleanly via timeout while heartbeat & poll continue.
        await asyncio.wait_for(client.all_done.wait(), timeout=5.0)
        assert client.polls > polls_before
        assert client.heartbeats > heartbeats_before
        stalled_result = client.results[stalled_cmd.id]
        assert stalled_result.ok is False
        assert stalled_result.error is not None
        assert stalled_result.error.code == "filesystem_timeout"

        # Unblock the simulated kernel stall and confirm clean worker recovery.
        release_stall.set()
        deadline = time.monotonic() + 2.0
        while fs_runner.stats().in_flight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert fs_runner.stats().stuck == 0
    finally:
        release_stall.set()
        await connection.aclose()
        fs_runner.close()


@pytest.mark.asyncio
async def test_search_and_ui_files_run_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, session_id = _make_store(tmp_path)
    workdir = config.default_workdir
    (workdir / "a.txt").write_text("alpha\n", encoding="utf-8")

    fs_runner = BlockingFilesystemRunner(max_workers=2, timeout_s=0.5)
    search_service = build_search_service(config, store, fs_runner=fs_runner)
    files_config = files_config_from_executor_config(config)
    files_service = FilesService(files_config, store, fs_runner=fs_runner)
    ui_files = UiFilesService(files_config, store, fs_runner=fs_runner)

    main_thread = threading.get_ident()
    observed_threads: list[int] = []
    real_iterdir = Path.iterdir

    def _recording_iterdir(self: Path) -> Any:
        observed_threads.append(threading.get_ident())
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _recording_iterdir)

    try:
        await search_service.tree_view(session_id, ".", depth=2, max_entries=50)
        await files_service.list_files(session_id, ".", recursive=False)
        await ui_files.execute("ui.files.list", {"path": "."})
        assert observed_threads
        assert all(tid != main_thread for tid in observed_threads)
    finally:
        fs_runner.close()


@pytest.mark.asyncio
async def test_blocking_fs_runner_propagates_contextvars() -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar(
        "test_fs_runner_ctx", default="unset"
    )
    runner = BlockingFilesystemRunner(max_workers=1, timeout_s=1.0)
    token = var.set("bound-state-store")
    try:
        observed = await runner.run(var.get, op="ctx_check")
        assert observed == "bound-state-store"
    finally:
        var.reset(token)
        runner.close()


@pytest.mark.asyncio
async def test_blocking_fs_runner_validation_close_and_wait_paths() -> None:
    with pytest.raises(ValueError, match="max_workers"):
        BlockingFilesystemRunner(max_workers=0)
    with pytest.raises(ValueError, match="timeout_s"):
        BlockingFilesystemRunner(max_workers=1, timeout_s=0)

    runner = BlockingFilesystemRunner(max_workers=1, timeout_s=1.0)
    assert runner.max_workers == 1
    assert runner.timeout_s == 1.0

    with pytest.raises(ValueError, match="timeout_s"):
        await runner.run(lambda: "x", timeout_s=0)

    # Non-stuck busy slot: second caller waits until first finishes, then succeeds.
    entered = threading.Event()
    release = threading.Event()

    def _hold() -> str:
        entered.set()
        release.wait(timeout=5.0)
        return "first"

    first_task = asyncio.create_task(runner.run(_hold, op="first"))
    deadline = time.monotonic() + 2.0
    while not entered.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert entered.is_set()

    # A caller with a short timeout times out while waiting for the busy slot.
    with pytest.raises(ExecutorOperationFailure) as wait_timeout:
        await runner.run(lambda: "never", timeout_s=0.05, op="wait_timeout")
    assert wait_timeout.value.code == "filesystem_timeout"

    # A waiter cancelled while queued cleans up its waiter cleanly.
    queued_cancel = asyncio.create_task(
        runner.run(lambda: "cancelled", timeout_s=1.0, op="queued_cancel")
    )
    await asyncio.sleep(0.02)
    queued_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued_cancel

    # Another waiter succeeds once the active worker finishes.
    second_task = asyncio.create_task(
        runner.run(lambda: "second", timeout_s=1.0, op="second")
    )
    await asyncio.sleep(0.02)
    release.set()
    assert await first_task == "first"
    assert await second_task == "second"

    # Closing rejects new work and is idempotent.
    runner.close()
    runner.close()
    with pytest.raises(ExecutorOperationFailure) as closed_err:
        await runner.run(lambda: "after_close", op="after_close")
    assert closed_err.value.code == "filesystem_closed"


@pytest.mark.asyncio
async def test_blocking_fs_runner_cancellation_and_abandoned_error() -> None:
    runner = BlockingFilesystemRunner(max_workers=1, timeout_s=1.0)
    entered = threading.Event()
    release = threading.Event()

    def _fail_after_stall() -> str:
        entered.set()
        release.wait(timeout=5.0)
        raise OSError("late fuse error")

    try:
        task = asyncio.create_task(
            runner.run(_fail_after_stall, op="cancel_and_fail")
        )
        deadline = time.monotonic() + 2.0
        while not entered.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert entered.is_set()

        # Cancelling caller marks worker as stuck until the underlying syscall returns.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=1, in_flight=1, stuck=1
        )

        # Unblocking lets the worker raise OSError (consumed without unhandled warning)
        # and automatically clears the stuck slot.
        release.set()
        deadline = time.monotonic() + 2.0
        while runner.stats().in_flight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert runner.stats() == FilesystemRunnerStats(
            max_workers=1, in_flight=0, stuck=0
        )
    finally:
        release.set()
        runner.close()
