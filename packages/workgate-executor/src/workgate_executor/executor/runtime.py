"""Executor composition owner for the long-lived machine process."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import JsonValue
from websockets.exceptions import ConnectionClosedOK

from workgate_core.config.executor import ExecutorConfig
from workgate_core.config.role_config import use_role_config
from workgate_core.persistence import use_state_store
from workgate_protocol.protocol.executor import (
    JOB_CANCEL_ATTEMPT_OP,
    JOB_LIST_ATTEMPTS_OP,
    JOB_LOOKUP_ATTEMPT_OP,
    JOB_RETRY_RESERVED_OP,
    JOB_START_RESERVED_OP,
    SESSION_CHANGE_WORKDIR_OP,
    SESSION_CREATE_OP,
    SESSION_LOOKUP_OP,
    SESSION_TERMINATE_OP,
    SHELL_LOOKUP_RESERVED_OP,
    SHELL_START_RESERVED_OP,
    ExecutorRuntimeOwnership,
)

from .agent import ExecutorAgentBridgeService
from .browser import BrowserService
from .dispatch import ExecutorDispatcher
from .errors import ExecutorResourceInventoryUnavailable
from .fs.files import files_config_from_executor_config
from .fs.fs_runner import BlockingFilesystemRunner
from .fs.ui_files import UiFilesService
from .gui import GuiService, build_gui_service
from .path import resolve_default_workdir, resolve_path
from .services import RuntimeServices, build_runtime_services
from .shell_service import ShellService
from .terminal.runtime import (
    TerminalRuntime,
    build_terminal_runtime,
    use_terminal_runtime,
)
from .tool_composition import build_executor_tool_dispatcher
from .transfers.peer_probe import PeerProbeManager, connect_peer_probe
from .transfers.peer_receiver import PeerReceiverManager
from .transfers.peer_sender import send_peer_transfer
from .ui_terminals import UiTerminalsService

logger = logging.getLogger(__name__)


class SourceCutoverDeferred(RuntimeError):
    """Resources are busy: retry after reconnect, without interrupting work."""


if TYPE_CHECKING:
    from workgate_protocol.protocol.executor import (
        ExecutorCommand,
        ExecutorHelloRequest,
        ExecutorHelloResponse,
    )

    from .connection import ExecutorConnection, RuntimePolicyAction
    from .profile import ExecutorProfile, ExecutorProfileStore
    from .sessions import ExecutorSessionService
    from .source.endpoint_migration import EndpointMigrationController
    from .source.runtime_update import (
        ExecutorRuntimeState,
        ExecutorRuntimeStateStore,
    )


def _peer_arg[T: (str, int, bool)](
    args: dict[str, JsonValue], key: str, expected_type: type[T]
) -> T:
    """Peer RPC metadata must use exact JSON types, without coercion."""
    value = args.get(key)
    if type(value) is not expected_type:
        raise ValueError(f"peer {key} must be {expected_type.__name__}")
    return cast(T, value)


@dataclass
class ExecutorRuntime:
    """Own the executor process's composed services and lifecycle."""

    config: ExecutorConfig
    """Resolved executor-owned machine authority."""
    services: RuntimeServices
    """Explicit shared state services owned by this executor."""
    agent_bridge: ExecutorAgentBridgeService
    """Executor-owned stdio Agent Bridge integration and credential boundary."""
    terminal_runtime: TerminalRuntime
    """Executor-owned raw-terminal bridge lifecycle."""
    dispatcher: ExecutorDispatcher
    """Executor-local machine operation dispatcher."""
    shell: ShellService
    """Executor-owned public shell and tracked-job resource service."""
    sessions: ExecutorSessionService
    """Executor-authoritative execution-session resource service."""
    ui_files: UiFilesService
    """Executor-owned internal WebUI file operations."""
    ui_terminals: UiTerminalsService
    """Executor-owned internal WebUI terminal operations."""
    profile_store: ExecutorProfileStore | None
    """Persistent executor profile store, when configured."""
    browser: BrowserService
    """Executor-owned ephemeral structured browser resources."""
    gui: GuiService
    """Executor-owned short-lived native desktop GUI observations."""
    peer_receiver: PeerReceiverManager
    """One-time trusted-overlay transfer listeners."""
    peer_probe: PeerProbeManager
    """Sessionless, one-use bounded connectivity-check listeners."""
    runtime_state_store: ExecutorRuntimeStateStore
    """Small persisted runtime ownership/update authority."""
    managed_service: bool = False
    """Whether this process is owned by the native executor service manager."""
    runtime_ownership: ExecutorRuntimeOwnership | None = None
    """Install provenance supplied by the managed-service definition."""
    fs_runner: BlockingFilesystemRunner = field(
        default_factory=BlockingFilesystemRunner
    )
    """Bounded off-loop runner for synchronous executor filesystem I/O."""
    connection: ExecutorConnection | None = field(default=None, init=False)
    """Live control reconnect loop when a profile exists."""
    _terminal_stream_tasks: set[asyncio.Task[None]] = field(
        default_factory=set, init=False, repr=False
    )
    _desktop_stream_tasks: set[asyncio.Task[None]] = field(
        default_factory=set, init=False, repr=False
    )
    _profile_lock: ExitStack | None = field(
        default=None, init=False, repr=False
    )
    _started: bool = field(default=False, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _source_cutover_fenced: bool = field(default=False, init=False, repr=False)
    _active_protocol_commands: int = field(default=0, init=False, repr=False)
    _prepared_source_version: str | None = field(
        default=None, init=False, repr=False
    )
    _endpoint_migration: EndpointMigrationController | None = field(
        default=None, init=False, repr=False
    )

    def _runtime_state(self) -> ExecutorRuntimeState:
        from .source.runtime_update import (
            ExecutorRuntimeState,
            detect_runtime_ownership,
        )

        if self.managed_service:
            return self.runtime_state_store.service_runtime_state(
                self.runtime_ownership
            )
        return ExecutorRuntimeState(ownership=detect_runtime_ownership())

    async def _build_reconnect_hello(self) -> ExecutorHelloRequest:
        """Build one complete authoritative executor resource inventory."""
        from .hello import build_executor_hello
        from .overlay import detect_tailscale_overlay

        runtime_state = self._runtime_state()
        overlay = await asyncio.to_thread(detect_tailscale_overlay)
        connected_control_url, endpoint_migration_ready = (
            self._endpoint_migration.hello_fields()
            if self._endpoint_migration is not None
            else (None, False)
        )

        with (
            use_role_config(self.config),
            use_state_store(self.services.state_store),
            use_terminal_runtime(self.terminal_runtime),
        ):
            for _attempt in range(2):
                before = self.sessions.inventory()
                session_ids = frozenset(str(row.session_id) for row in before)
                shells, jobs = await self.shell.reconnect_inventory(session_ids)
                sessions = self.sessions.inventory()
                if (
                    frozenset(str(row.session_id) for row in sessions)
                    == session_ids
                ):
                    return build_executor_hello(
                        self.config,
                        sessions=sessions,
                        shells=shells,
                        jobs=jobs,
                        runtime_ownership=runtime_state.ownership,
                        overlay=overlay,
                        connected_control_url=connected_control_url,
                        endpoint_migration_ready=endpoint_migration_ready,
                    )
        raise ExecutorResourceInventoryUnavailable(
            "session inventory changed while reconnect snapshot was built"
        )

    async def require_source_cutover_idle(self) -> None:
        """Refuse a source cutover while existing work may still be active.

        Sessions alone are durable metadata, not evidence of a running process.
        The existing reconnect inventory is authoritative for shells and jobs.
        This is a preflight, not permission to restart a native service.
        """
        from workgate_core.jobs.state import CONFIRMED_TERMINAL_STATUSES

        connection = self.connection
        if connection is None or not self._started:
            raise RuntimeError(
                "source cutover requires a running Executor connection"
            )
        if (
            connection.active_command_count
            or self._terminal_stream_tasks
            or self._desktop_stream_tasks
        ):
            raise SourceCutoverDeferred(
                "source cutover deferred: commands or terminal streams active"
            )

        inventory = await self._build_reconnect_hello()
        if (
            inventory.shells
            or any(row.has_persistent_shells for row in inventory.sessions)
            or any(row.has_active_jobs for row in inventory.sessions)
            or any(
                job.status not in CONFIRMED_TERMINAL_STATUSES
                and not (job.status == "lost" and job._shell_absence_confirmed)
                for job in inventory.jobs
            )
        ):
            raise SourceCutoverDeferred(
                "source cutover deferred: persistent shells or jobs present"
            )
        # Reconnect inventory covers session-owned resources; unowned WebUI
        # shells may also be alive. Query the existing authoritative backend.
        from .shell.shell import authoritative_persistent_shell_ids_execute

        with (
            use_role_config(self.config),
            use_state_store(self.services.state_store),
            use_terminal_runtime(self.terminal_runtime),
        ):
            active_shells = await authoritative_persistent_shell_ids_execute(
                self.config, self.shell.store
            )
        if active_shells is None:
            raise ExecutorResourceInventoryUnavailable(
                "persistent shell inventory is not authoritative"
            )
        if active_shells:
            raise SourceCutoverDeferred(
                "source cutover deferred: persistent shells present"
            )

        if (
            await self.browser.has_active_resources()
            or await self.peer_receiver.has_active_resources()
            or await self.peer_probe.has_active_resources()
            or self.terminal_runtime.bridges.has_active_resources()
            or self.terminal_runtime.conpty.active()
        ):
            raise SourceCutoverDeferred(
                "source cutover deferred: browser, transfer or terminal resources active"
            )

        # Recheck work that could have changed during the inventory snapshot.
        if (
            connection.active_command_count
            or self._terminal_stream_tasks
            or self._desktop_stream_tasks
        ):
            raise SourceCutoverDeferred(
                "source cutover deferred: commands or terminal streams active"
            )

    async def handoff_prepared_source_update(self, target: str) -> None:
        """Dispatch an already prepared release, never declare cutover success.

        Called only from incompatible Hello policy after the old process has
        drained offered commands; admission is fenced across idle verification
        and native handoff.
        """
        from workgate_core.platform.host import HostOS, host_os
        from workgate_protocol.protocol.executor import ExecutorRuntimeOwnership

        from .service import ExecutorServiceManager
        from .source.runtime_update import ExecutorRuntimeUpdateStatus

        state = self._runtime_state()
        if (
            not self.managed_service
            or state.ownership is not ExecutorRuntimeOwnership.SOURCE
            or state.update_status is not ExecutorRuntimeUpdateStatus.PENDING
            or state.update_target_version != target
        ):
            raise RuntimeError("no matching prepared managed source update")

        # Same event loop as the protocol dispatcher: no await between checking
        # in-flight commands and closing admission. No extra lock/state manager.
        if self._source_cutover_fenced or self._active_protocol_commands:
            raise SourceCutoverDeferred(
                "source cutover deferred: protocol commands active"
            )
        self._source_cutover_fenced = True
        submitting = False
        try:
            await self.require_source_cutover_idle()
            manager = ExecutorServiceManager(self.config)
            system = host_os()
            if system is HostOS.LINUX:
                handoff = manager.schedule_linux_source_cutover
            elif system is HostOS.WINDOWS:
                handoff = manager.schedule_windows_source_cutover
            elif system is HostOS.MACOS:
                handoff = manager.schedule_macos_source_cutover
            else:
                raise RuntimeError(
                    "native source cutover is unsupported on this host"
                )

            # Persist the attempt BEFORE scheduling: the independent switch
            # can stop this process, and a rollback must not auto-restart it
            # into an uncontrolled repeated cutover loop.
            self.runtime_state_store.set_update(
                ExecutorRuntimeUpdateStatus.DISPATCHED,
                target_version=target,
                detail="native cutover requested; awaiting compatible hello",
            )
            submitting = True
            await asyncio.to_thread(handoff, target)
        except BaseException as exc:
            # Cancellation cannot stop an already-running to_thread scheduler:
            # it may still submit the switch. Keep admission closed if its
            # outcome is unknown; only definite failures reopen the entrance.
            if not (submitting and isinstance(exc, asyncio.CancelledError)):
                self._source_cutover_fenced = False
            raise

    async def _handle_runtime_policy(
        self, policy: ExecutorHelloResponse
    ) -> RuntimePolicyAction:
        """Apply exact-version policy without mutating externally owned installs."""
        from workgate_protocol.protocol.executor import ExecutorRuntimeOwnership

        from .connection import RuntimePolicyAction
        from .source.runtime_update import ExecutorRuntimeUpdateStatus

        state = self._runtime_state()
        if not policy.runtime_update_required:
            # A compatible Hello does not by itself prove the independently
            # scheduled native switch started the intended source release.
            if (
                self.managed_service
                and state.ownership is ExecutorRuntimeOwnership.SOURCE
                and state.update_status
                is ExecutorRuntimeUpdateStatus.DISPATCHED
            ):
                from workgate_core.version import __version__

                if state.update_target_version != __version__:
                    return RuntimePolicyAction.BLOCK
            self._prepared_source_version = None
            if self.managed_service:
                self.runtime_state_store.set_update(
                    ExecutorRuntimeUpdateStatus.IDLE
                )
            return RuntimePolicyAction.CONTINUE

        target = policy.required_workgate_version
        if (
            state.ownership is ExecutorRuntimeOwnership.SOURCE
            and self.managed_service
        ):
            from .service import ExecutorServiceManager

            manager = ExecutorServiceManager(self.config)
            # SOURCE also includes user-managed checkouts. Do not take over.
            try:
                checkout = await asyncio.to_thread(
                    manager.verified_source_checkout
                )
            except Exception:
                checkout = None
            if checkout is not None:
                # An old-version Hello after an external handoff proves the
                # cutover remains unconfirmed. Never start a second native
                # task, even if Control has since advanced the target version.
                if (
                    state.update_status
                    is ExecutorRuntimeUpdateStatus.DISPATCHED
                ):
                    from workgate_core.version import __version__

                    # A new runtime that HAS reached the previous target may
                    # legitimately discover an even newer Control version.
                    # Only a still-old runtime must not repeat cutover.
                    if state.update_target_version != __version__:
                        # Keep DISPATCHED as a durable no-retry guard. Writing
                        # FAILED here would permit a second old-runtime Hello
                        # to schedule another competing native handoff.
                        return RuntimePolicyAction.BLOCK
                try:
                    if self._prepared_source_version != target:
                        await manager.prepare_source_update(target)
                        self._prepared_source_version = target
                except Exception as exc:
                    # Keep deterministic version/provenance failures blocked.
                    # Transient release/network failures can re-Hello with the
                    # connection's existing bounded reconnect backoff.
                    import subprocess

                    import httpx

                    retryable = isinstance(
                        exc,
                        (
                            httpx.TransportError,
                            ConnectionError,
                            TimeoutError,
                            subprocess.TimeoutExpired,
                        ),
                    ) or (
                        isinstance(exc, httpx.HTTPStatusError)
                        and (
                            exc.response.status_code in (408, 429)
                            or exc.response.status_code >= 500
                        )
                    )
                    # An exception message could reveal a network credential.
                    self.runtime_state_store.set_update(
                        ExecutorRuntimeUpdateStatus.FAILED,
                        target_version=target,
                        detail=f"source preparation failed ({type(exc).__name__})",
                    )
                    logger.warning(
                        "Source runtime staging failed (%s)",
                        type(exc).__name__,
                    )
                    if retryable:
                        # ExecutorConnection already reconnects with a bounded
                        # delay after ConnectionError, without polling commands.
                        raise ConnectionError(
                            "source release temporarily unavailable"
                        ) from exc
                    return RuntimePolicyAction.BLOCK
                else:
                    self.runtime_state_store.set_update(
                        ExecutorRuntimeUpdateStatus.PENDING,
                        target_version=target,
                        detail="source release prepared; native cutover pending",
                    )

                try:
                    await self.handoff_prepared_source_update(target)
                except SourceCutoverDeferred as exc:
                    # Existing connection backoff retries only once a fresh
                    # Hello has again proved the required target.
                    raise ConnectionError(
                        "source cutover deferred while user work is active"
                    ) from exc
                except ExecutorResourceInventoryUnavailable:
                    raise
                except Exception as exc:
                    self.runtime_state_store.set_update(
                        ExecutorRuntimeUpdateStatus.FAILED,
                        target_version=target,
                        detail=f"native cutover could not be scheduled ({type(exc).__name__})",
                    )
                    logger.warning(
                        "Managed source cutover dispatch failed (%s)",
                        type(exc).__name__,
                    )
                    return RuntimePolicyAction.BLOCK
                # An accepted handoff is not a successful upgrade: the old
                # runtime remains quiescent until the service switch takes over.
                return RuntimePolicyAction.HANDOFF

        # Legacy frozen executors require an explicit migration; no binary
        # archives are distributed or replaced by this source runtime.
        guidance = (
            "migrate the legacy frozen Executor to managed source + uv"
            if state.ownership is ExecutorRuntimeOwnership.CONTROL_MANAGED
            else "use the installation owner to update it"
        )
        error = RuntimeError(
            f"control requires Workgate {target}, but runtime ownership is "
            f"{state.ownership.value}; {guidance}"
        )
        if self.managed_service:
            self.runtime_state_store.set_update(
                ExecutorRuntimeUpdateStatus.REQUIRED,
                target_version=target,
                detail=str(error),
            )
            return RuntimePolicyAction.BLOCK
        raise error

    async def start(self) -> None:
        """Start resources owned by this executor runtime."""
        if self._closed:
            raise RuntimeError(
                "ExecutorRuntime cannot be restarted after close"
            )
        if self._started:
            return
        profile_lock = ExitStack()
        terminal_started = False
        connection: ExecutorConnection | None = None
        try:
            await self.terminal_runtime.start()
            terminal_started = True
            profile_store = self.profile_store
            profile: ExecutorProfile | None = None
            migration_record = None
            migration_store = None
            if profile_store is not None:
                from .source.endpoint_migration import (
                    EndpointMigrationController,
                    ExecutorEndpointMigrationStore,
                )

                migration_store = ExecutorEndpointMigrationStore(
                    self.services.state_store, profile_store
                )
                profile, migration_record = migration_store.recover()
            if profile is not None and migration_store is not None:
                from .connection import ExecutorConnection
                from .control_client import ExecutorControlClient
                from .profile import executor_run_lock
                from .source.endpoint_migration import (
                    EndpointMigrationController,
                )

                profile_lock.enter_context(
                    executor_run_lock(self.services.state_store)
                )
                client = ExecutorControlClient(profile)
                controller = EndpointMigrationController(
                    migration_store,
                    client,
                    profile,
                    retry_after=(
                        migration_record.retry_after
                        if migration_record is not None
                        else 0.0
                    ),
                )
                self._endpoint_migration = controller
                from .connection_status import ExecutorConnectionStatusStore
                from .result_outbox import ExecutorResultOutbox

                connection_status = ExecutorConnectionStatusStore(
                    self.services.state_store
                )
                connection = ExecutorConnection.from_client(
                    client,
                    hello_factory=self._build_reconnect_hello,
                    execute=self._execute_protocol_command,
                    max_concurrent_commands=self.config.max_concurrent_commands,
                    result_outbox=ExecutorResultOutbox(
                        self.config.state_dir, profile
                    ),
                    runtime_policy_handler=self._handle_runtime_policy,
                    endpoint_migration_handler=controller.handle_migration,
                    endpoint_failover_handler=controller.handle_failover,
                    status_callback=connection_status.record,
                    poll_callback=connection_status.record_poll,
                )
                connection.start()
        except BaseException:
            if connection is not None:
                await connection.aclose()
            profile_lock.close()
            if terminal_started:
                await self.terminal_runtime.aclose()
            self._closed = True
            raise
        self.connection = connection
        self._profile_lock = profile_lock
        self._started = True

    async def _execute_protocol_command(self, command: ExecutorCommand) -> Any:
        """Enter the executor command path before any operation can start."""
        if self._source_cutover_fenced:
            raise RuntimeError("Executor source cutover in progress")
        self._active_protocol_commands += 1
        try:
            with (
                use_role_config(self.config),
                use_state_store(self.services.state_store),
                use_terminal_runtime(self.terminal_runtime),
            ):
                return await self._execute_protocol_command_with_state(command)
        finally:
            self._active_protocol_commands -= 1

    async def _execute_protocol_command_with_state(
        self, command: ExecutorCommand
    ):
        """Adapt executor protocol envelopes to owned operation services."""
        if command.op == "gui.stream.attach":
            if command.session_id is not None:
                raise ValueError(
                    "gui.stream.attach is an internal sessionless command"
                )
            profile_store = self.profile_store
            profile = None if profile_store is None else profile_store.load()
            if profile is None:
                raise RuntimeError("Desktop stream requires a paired Executor")
            stream_id = _peer_arg(command.args, "stream_id", str)
            session_id = _peer_arg(command.args, "session_id", str)
            window_id = _peer_arg(command.args, "window_id", str)
            if (
                not 0 < len(session_id) <= 128
                or not 0 < len(window_id.encode("utf-8")) <= 1024
            ):
                raise ValueError(
                    "Desktop session or window identifier is invalid"
                )
            from .gui.stream import connect_executor_desktop_stream
            from .tool_session.lifecycle import session_lifecycle_lock

            async with session_lifecycle_lock(session_id):
                windows = await self.gui.list_windows(session_id)
                if not any(
                    isinstance(window, dict)
                    and str(window.get("id")) == window_id
                    for window in windows["windows"]
                ):
                    raise ValueError("Selected Desktop window is unavailable")
            stream = await connect_executor_desktop_stream(
                profile,
                self.gui,
                stream_id=stream_id,
                session_id=session_id,
                window_id=window_id,
            )
            task = asyncio.create_task(stream.run())
            self._desktop_stream_tasks.add(task)
            task.add_done_callback(
                lambda done: self._desktop_stream_done(
                    done, stream_id=stream.stream_id
                )
            )
            return {"stream_id": stream.stream_id, "connected": True}
        if command.op == "terminal.attach":
            if command.session_id is not None:
                raise ValueError("terminal.attach must not carry session_id")
            profile_store = self.profile_store
            profile = None if profile_store is None else profile_store.load()
            if profile is None:
                raise RuntimeError(
                    "terminal.attach requires a paired executor profile"
                )
            stream_id = command.args.get("stream_id")
            shell_id = command.args.get("shell_id")
            if not isinstance(stream_id, str) or not stream_id:
                raise ValueError("terminal.attach requires stream_id")
            if not isinstance(shell_id, str) or not shell_id:
                raise ValueError("terminal.attach requires shell_id")
            cols_arg = command.args.get("cols")
            rows_arg = command.args.get("rows")
            if cols_arg is not None and not isinstance(
                cols_arg, (str, int, float)
            ):
                raise ValueError("terminal.attach cols must be numeric")
            if rows_arg is not None and not isinstance(
                rows_arg, (str, int, float)
            ):
                raise ValueError("terminal.attach rows must be numeric")
            from .terminal.stream import connect_executor_terminal_stream

            stream = await connect_executor_terminal_stream(
                profile,
                stream_id=stream_id,
                shell_id=shell_id,
                cols=120 if cols_arg is None else int(cols_arg),
                rows=36 if rows_arg is None else int(rows_arg),
            )
            task = asyncio.create_task(stream.run())
            self._terminal_stream_tasks.add(task)
            task.add_done_callback(
                lambda done: self._terminal_stream_done(
                    done, stream_id=stream.stream_id
                )
            )
            return {
                "stream_id": stream.stream_id,
                "shell_id": stream.shell_id,
                "backend": stream.backend,
                "connected": True,
            }
        if (
            command.op == "dashboard_snapshot"
            and command.session_id is not None
        ):
            raise ValueError("dashboard_snapshot must not carry session_id")
        if command.op == "ui.config.save":
            if command.session_id is not None or set(command.args) != {
                "revision",
                "changes",
            }:
                raise ValueError("Invalid config save request")
            from workgate_core.config.editing import (
                ConfigEditError,
                save_config,
            )
            from workgate_core.config.inspection import current_startup_config

            snapshot = current_startup_config("executor")
            if snapshot is None:
                raise RuntimeError(
                    "Executor startup configuration is unavailable"
                )
            revision = command.args["revision"]
            changes = command.args["changes"]
            if not isinstance(revision, str) or not isinstance(changes, dict):
                raise ValueError("Invalid config save request")
            try:
                return {
                    "revision": await asyncio.to_thread(
                        save_config,
                        snapshot,
                        revision=revision,
                        changes=changes,
                    )
                }
            except ConfigEditError as exc:
                return {"error": exc.code, "status": exc.status}
        if command.op == "ui.config.apply":
            if command.session_id is not None or set(command.args) != {
                "revision"
            }:
                raise ValueError("Invalid config apply request")
            from workgate_core.config.editing import (
                ConfigEditError,
                validate_apply,
            )
            from workgate_core.config.inspection import current_startup_config
            from workgate_core.supervisor import restart_status

            snapshot = current_startup_config("executor")
            if snapshot is None:
                raise RuntimeError(
                    "Executor startup configuration is unavailable"
                )
            state = restart_status()
            if state not in {"healthy", "recovered"}:
                return {"error": "ParentUnavailable", "status": 409}
            revision = command.args["revision"]
            if not isinstance(revision, str):
                raise ValueError("Invalid config apply request")
            try:
                await asyncio.to_thread(
                    validate_apply, snapshot, revision=revision
                )
            except ConfigEditError as exc:
                return {"error": exc.code, "status": exc.status}
            # The connection submits the successful result to Control *before*
            # triggering the Parent; this handler only validates and accepts.
            return {"status": "queued"}
        if command.op == "ui.config.inspect":
            if command.session_id is not None or command.args:
                raise ValueError(
                    "config inspection cannot be session-bound or parameterized"
                )
            from workgate_core.config.inspection import current_startup_config

            snapshot = current_startup_config("executor")
            if snapshot is None:
                raise RuntimeError(
                    "Executor startup configuration is unavailable"
                )
            from workgate_core.supervisor import restart_status

            data = await asyncio.to_thread(snapshot.describe)
            return {**data, "apply_status": restart_status()}
        if command.op == "ui.executor_diagnostics":
            if command.session_id is not None or command.args:
                raise ValueError(
                    "executor diagnostics accept no Session or arguments"
                )
            from .diagnostics import executor_diagnostics

            return await asyncio.to_thread(executor_diagnostics, self.config)
        if command.op in {
            "ui.mcp.auth",
            "ui.mcp.manage",
            "ui.mcp.test",
            "ui.skill.manage",
            "ui.skill.files",
        }:
            if command.session_id is not None:
                raise ValueError(
                    "Executor administration cannot be session-bound"
                )
            from .integration_admin import manage_executor_integration

            return await manage_executor_integration(
                self.config, command.op, command.args
            )
        if command.op.startswith("ui.files."):
            if command.session_id is not None:
                raise ValueError(
                    "internal UI file operations must not carry session_id"
                )
            return await self.ui_files.execute(command.op, dict(command.args))
        if command.op.startswith("ui.terminals."):
            if command.session_id is not None:
                raise ValueError(
                    "internal UI terminal operations must not carry session_id"
                )
            return await self.ui_terminals.execute(
                command.op, dict(command.args)
            )
        if command.op in {
            SESSION_CREATE_OP,
            SESSION_LOOKUP_OP,
            SESSION_TERMINATE_OP,
            SESSION_CHANGE_WORKDIR_OP,
        }:
            if command.session_id is None:
                raise ValueError(f"{command.op} requires session_id")
            session_id = str(command.session_id)
            if command.op == SESSION_CREATE_OP:
                workdir = command.args.get("workdir")
                label = command.args.get("label")
                if workdir is not None and (
                    not isinstance(workdir, str) or not workdir
                ):
                    raise ValueError(
                        "session.create workdir must be a non-empty string or null"
                    )
                if label is not None and not isinstance(label, str):
                    raise ValueError(
                        "session.create label must be a string or null"
                    )
                return await self.sessions.create(
                    session_id,
                    workdir=workdir,
                    label=label,
                )
            if command.op == SESSION_LOOKUP_OP:
                return self.sessions.lookup(session_id)
            if command.op == SESSION_TERMINATE_OP:
                async with self.peer_receiver.session_lifecycle(session_id):
                    return await self.sessions.terminate(session_id)
            workdir = command.args.get("workdir")
            if not isinstance(workdir, str) or not workdir:
                raise ValueError("session.change_workdir requires workdir")
            async with self.peer_receiver.session_lifecycle(session_id):
                return await self.sessions.change_workdir(session_id, workdir)

        if command.op == JOB_START_RESERVED_OP:
            if command.session_id is None:
                raise ValueError("Reserved Job creation requires session_id")
            return await self.shell.start_reserved_job(
                str(command.session_id), dict(command.args)
            )

        if command.op == JOB_LIST_ATTEMPTS_OP:
            if command.session_id is None:
                raise ValueError("Reserved Job list requires session_id")
            return await self.shell.jobs.list_reserved_attempts(
                str(command.session_id), dict(command.args)
            )

        if command.op in {
            JOB_RETRY_RESERVED_OP,
            JOB_LOOKUP_ATTEMPT_OP,
            JOB_CANCEL_ATTEMPT_OP,
        }:
            if command.session_id is None:
                raise ValueError("Reserved Job attempt requires session_id")
            return await self.shell.jobs.reserved_attempt(
                str(command.session_id),
                dict(command.args),
                operation={
                    JOB_RETRY_RESERVED_OP: "retry",
                    JOB_LOOKUP_ATTEMPT_OP: "lookup",
                    JOB_CANCEL_ATTEMPT_OP: "cancel",
                }[command.op],
            )

        if command.op in {SHELL_START_RESERVED_OP, SHELL_LOOKUP_RESERVED_OP}:
            if command.session_id is None:
                raise ValueError("Reserved Shell operation requires session_id")
            handler = (
                self.shell.start_reserved_shell
                if command.op == SHELL_START_RESERVED_OP
                else self.shell.lookup_reserved_shell
            )
            return await handler(str(command.session_id), dict(command.args))

        args = dict(command.args)
        if command.session_id is not None:
            args.setdefault("session_id", command.session_id)
        if command.op.startswith("peer.probe_"):
            if command.session_id is not None:
                raise ValueError(
                    "peer connectivity diagnostics cannot carry session_id"
                )
            if command.op == "peer.probe_prepare":
                return await self.peer_probe.prepare(
                    _peer_arg(args, "tailnet_id", str)
                )
            if command.op == "peer.probe_cancel":
                await self.peer_probe.cancel(_peer_arg(args, "probe_id", str))
                return {"cancelled": True}
            if command.op == "peer.probe_connect":
                return await connect_peer_probe(
                    host=_peer_arg(args, "host", str),
                    port=_peer_arg(args, "port", int),
                    token=_peer_arg(args, "token", str),
                    tailnet_id=_peer_arg(args, "tailnet_id", str),
                )
            raise ValueError("Unknown peer probe operation")
        if command.op == "transfer.peer_prepare":
            if command.session_id is None:
                raise ValueError("peer prepare requires a destination session")
            return await self.peer_receiver.prepare(
                session_id=str(command.session_id),
                path=_peer_arg(args, "path", str),
                transfer_id=_peer_arg(args, "transfer_id", str),
                expected_bytes=_peer_arg(args, "expected_bytes", int),
                expected_sha256=_peer_arg(args, "expected_sha256", str),
                overwrite=_peer_arg(args, "overwrite", bool),
                tailnet_id=_peer_arg(args, "tailnet_id", str),
            )
        if command.op == "transfer.peer_send":
            if command.session_id is None:
                raise ValueError("peer send requires a source session")
            return await send_peer_transfer(
                self.config,
                self.services.tool_session_store,
                session_id=str(command.session_id),
                path=_peer_arg(args, "path", str),
                transfer_id=_peer_arg(args, "transfer_id", str),
                host=_peer_arg(args, "host", str),
                port=_peer_arg(args, "port", int),
                token=_peer_arg(args, "token", str),
                tailnet_id=_peer_arg(args, "tailnet_id", str),
                expected_bytes=_peer_arg(args, "expected_bytes", int),
                expected_sha256=_peer_arg(args, "expected_sha256", str),
                chunk_size=(
                    _peer_arg(args, "chunk_size", int)
                    if "chunk_size" in args
                    else None
                ),
                unbound_temp=(
                    _peer_arg(args, "_workgate_unbound_temp", bool)
                    if "_workgate_unbound_temp" in args
                    else False
                ),
            )
        if command.op in {"transfer.peer_status", "transfer.peer_cancel"}:
            if command.session_id is None:
                raise ValueError(
                    "peer operation requires a destination session"
                )
            transfer_id = _peer_arg(args, "transfer_id", str)
            session_id = str(command.session_id)
            if command.op == "transfer.peer_status":
                return {
                    "state": self.peer_receiver.status(
                        transfer_id, session_id=session_id
                    )
                }
            cancelled = await self.peer_receiver.cancel(
                transfer_id,
                session_id=session_id,
                preserve_received=(
                    _peer_arg(args, "preserve_received", bool)
                    if "preserve_received" in args
                    else False
                ),
            )
            return {"cancelled": cancelled}
        if command.op in {"transfer.http_upload", "transfer.http_download"}:
            profile_store = self.profile_store
            profile = None if profile_store is None else profile_store.load()
            if profile is None:
                raise RuntimeError(
                    "raw transfer requires a paired executor profile"
                )
            from .transfers.transfer_http import (
                download_from_control,
                upload_to_control,
            )

            handler = (
                upload_to_control
                if command.op == "transfer.http_upload"
                else download_from_control
            )
            return await handler(
                profile,
                self.config,
                self.services.tool_session_store,
                args,
            )
        if command.op in {"transfer.url_upload", "transfer.url_download"}:
            from .transfers.transfer_http import (
                download_from_url,
                upload_to_url,
            )

            handler = (
                upload_to_url
                if command.op == "transfer.url_upload"
                else download_from_url
            )
            return await handler(
                self.config,
                self.services.tool_session_store,
                args,
            )
        return await self.dispatcher.execute(command.op, args)

    def _terminal_stream_done(
        self, task: asyncio.Task[None], *, stream_id: str
    ) -> None:
        self._terminal_stream_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and not isinstance(error, ConnectionClosedOK):
            # Exception messages and tracebacks can contain terminal data
            # or credentials. Only report the validated id and error type.
            logger.warning(
                "Terminal stream %s failed (%s)",
                stream_id,
                type(error).__name__,
            )

    def _desktop_stream_done(
        self, task: asyncio.Task[None], *, stream_id: str
    ) -> None:
        self._desktop_stream_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning(
                "Desktop stream %s failed (%s)", stream_id, type(error).__name__
            )

    async def aclose(self) -> None:
        """Close executor-owned live resources; failed cleanup remains retryable."""
        connection = self.connection
        self.connection = None
        profile_lock = self._profile_lock
        self._profile_lock = None
        self._closed = True
        self._started = False
        try:
            if connection is not None:
                await connection.aclose()
        finally:
            stream_tasks = tuple(
                self._terminal_stream_tasks | self._desktop_stream_tasks
            )
            self._terminal_stream_tasks.clear()
            self._desktop_stream_tasks.clear()
            for task in stream_tasks:
                task.cancel()
            if stream_tasks:
                await asyncio.gather(*stream_tasks, return_exceptions=True)
            try:
                if profile_lock is not None:
                    profile_lock.close()
            finally:
                try:
                    try:
                        try:
                            try:
                                await self.peer_probe.aclose()
                            finally:
                                await self.peer_receiver.aclose()
                        finally:
                            await self.gui.aclose()
                    finally:
                        await self.browser.aclose()
                finally:
                    try:
                        await self.terminal_runtime.aclose()
                    finally:
                        self.fs_runner.close()

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[ExecutorRuntime]:
        """Run the executor ownership scope with deterministic cleanup."""
        try:
            await self.start()
            yield self
        finally:
            await self.aclose()


def build_executor_runtime(
    config: ExecutorConfig,
    *,
    enable_control_connection: bool = True,
    managed_service: bool = False,
    runtime_ownership: ExecutorRuntimeOwnership | None = None,
) -> ExecutorRuntime:
    """Construct one executor-owned runtime graph."""

    def executor_path_resolver(
        path: str | Path,
        *,
        must_exist: bool = False,
        allow_missing_parent: bool = True,
        follow_final_symlink: bool = True,
    ) -> Path:
        return resolve_path(
            path,
            base=resolve_default_workdir(config.default_workdir),
            must_exist=must_exist,
            allow_missing_parent=allow_missing_parent,
            follow_final_symlink=follow_final_symlink,
        )

    services = build_runtime_services(
        config, path_resolver=executor_path_resolver
    )
    profile_store = None
    if enable_control_connection:
        from .profile import ExecutorProfileStore

        profile_store = ExecutorProfileStore(services.state_store)
    from .sessions import ExecutorSessionService

    shell_service = ShellService(config, services.tool_session_store)
    agent_bridge = ExecutorAgentBridgeService(
        config, services.tool_session_store
    )
    browser_service = BrowserService(config, services.tool_session_store)
    gui_service = build_gui_service(config, services.tool_session_store)
    from .source.runtime_update import ExecutorRuntimeStateStore

    runtime_state_store = ExecutorRuntimeStateStore(services.state_store)
    fs_runner = BlockingFilesystemRunner()
    return ExecutorRuntime(
        config=config,
        services=services,
        agent_bridge=agent_bridge,
        shell=shell_service,
        terminal_runtime=build_terminal_runtime(
            idle_timeout_s=config.ui_terminal_idle_timeout_s,
            max_connections=config.ui_terminal_max_connections,
        ),
        dispatcher=build_executor_tool_dispatcher(
            config,
            services.tool_session_store,
            shell_service=shell_service,
            agent_bridge_service=agent_bridge,
            browser_service=browser_service,
            gui_service=gui_service,
            fs_runner=fs_runner,
        ),
        sessions=ExecutorSessionService(
            config,
            services.tool_session_store,
            shell_service,
            browser_service,
            gui_service,
            fs_runner=fs_runner,
        ),
        ui_files=UiFilesService(
            files_config_from_executor_config(config),
            services.tool_session_store,
            fs_runner=fs_runner,
        ),
        ui_terminals=UiTerminalsService(shell_service),
        profile_store=profile_store,
        browser=browser_service,
        gui=gui_service,
        peer_receiver=PeerReceiverManager(config, services.tool_session_store),
        peer_probe=PeerProbeManager(),
        runtime_state_store=runtime_state_store,
        managed_service=managed_service,
        runtime_ownership=runtime_ownership,
        fs_runner=fs_runner,
    )
