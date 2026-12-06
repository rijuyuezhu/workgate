"""Executor reconnect, heartbeat, polling, and ordinary command execution."""

import asyncio
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import StrEnum
from typing import Any, Protocol

from pydantic import JsonValue, TypeAdapter

from workgate_core.utils.serialization import to_jsonable
from workgate_protocol.errors import tool_error_payload
from workgate_protocol.protocol.errors import ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    EXECUTOR_CAPABILITY_GUI,
    JOB_CANCEL_ATTEMPT_OP,
    JOB_RETRY_RESERVED_OP,
    JOB_START_RESERVED_OP,
    SHELL_START_RESERVED_OP,
    ExecutorCommand,
    ExecutorEndpointMigrationOffer,
    ExecutorHeartbeatResponse,
    ExecutorHelloRequest,
    ExecutorHelloResponse,
    ExecutorResult,
    OperationError,
)

from .connection_status import ConnectionPhase
from .control_client import ExecutorControlClient, ExecutorControlError
from .errors import (
    ExecutorOperationFailure,
    ExecutorResourceInventoryUnavailable,
)
from .gui import gui_capability_available
from .result_outbox import ExecutorResultOutbox, ResultOutboxFullError

logger = logging.getLogger(__name__)

_JSON_VALUE = TypeAdapter(JsonValue)
_INITIAL_RETRY_DELAY_S = 0.5
_MAX_RETRY_DELAY_S = 30.0
_TRANSFER_ORDERED_OPS = frozenset(
    {
        "transfer_abandon_import",
        "transfer_abort_write",
        "transfer_begin_write",
        "transfer_finish_write",
        "transfer.http_download",
        "transfer.peer_prepare",
        "transfer.peer_send",
        "transfer.peer_cancel",
        "transfer.peer_status",
        "transfer.http_upload",
        "transfer.url_download",
        "transfer.url_upload",
        "transfer_release_receipts",
        "transfer_unpack_archive",
        "transfer_write_chunk",
    }
)


def executor_retry_delay(attempt: int, random_value: float) -> float:
    """Return bounded exponential reconnect delay with symmetric jitter."""
    base = min(
        _INITIAL_RETRY_DELAY_S * (2 ** min(max(0, attempt), 10)),
        _MAX_RETRY_DELAY_S,
    )
    jittered = base * (0.75 + 0.5 * random_value)
    return min(_MAX_RETRY_DELAY_S, max(0.0, jittered))


type CommandExecutor = Callable[[ExecutorCommand], Any]
type HelloFactory = Callable[
    [], ExecutorHelloRequest | Awaitable[ExecutorHelloRequest]
]
type Sleep = Callable[[float], Awaitable[None]]
type ConnectionStatusCallback = Callable[[ConnectionPhase, str | None], None]


class RuntimePolicyAction(StrEnum):
    """Connection action selected after control runtime policy is known."""

    CONTINUE = "continue"
    RESTART = "restart"
    BLOCK = "block"
    HANDOFF = "handoff"


type RuntimePolicyHandler = Callable[
    [ExecutorHelloResponse], Awaitable[RuntimePolicyAction]
]
type EndpointMigrationHandler = Callable[
    [ExecutorEndpointMigrationOffer], Awaitable[bool]
]
type EndpointFailoverHandler = Callable[[ExecutorControlError], Awaitable[bool]]
type _CommandOrderKey = tuple[str, str]


def _command_order_key(command: ExecutorCommand) -> _CommandOrderKey | None:
    if command.session_id is not None and command.op in {
        "session.create",
        "session.terminate",
    }:
        return ("session", str(command.session_id))
    if command.op in _TRANSFER_ORDERED_OPS:
        transfer_id = command.args.get("transfer_id")
        if isinstance(transfer_id, str) and transfer_id:
            return ("transfer", transfer_id)
    return None


def _affects_reconnect_inventory(command: ExecutorCommand) -> bool:
    if command.op in {
        "session.create",
        "session.terminate",
        "session.change_workdir",
        JOB_START_RESERVED_OP,
        JOB_RETRY_RESERVED_OP,
        JOB_CANCEL_ATTEMPT_OP,
        SHELL_START_RESERVED_OP,
        "start_persistent_shell",
        "send_persistent_shell_input",
        "resize_persistent_shell",
        "read_persistent_shell_output",
        "kill_persistent_shell",
        "list_persistent_shells",
        "job",
    }:
        return True
    if command.op in {"bash", "run_python_code"}:
        return bool(
            command.args.get("async_", False)
            or command.args.get("pty", False)
            or command.args.get("persist_on_timeout", False)
        )
    return False


class _ControlClient(Protocol):
    async def hello(
        self, message: ExecutorHelloRequest
    ) -> ExecutorHelloResponse: ...

    async def heartbeat(self) -> ExecutorHeartbeatResponse | None: ...

    async def poll(self, *, timeout_s: float) -> ExecutorCommand | None: ...

    async def submit_result(self, result: ExecutorResult) -> None: ...

    async def aclose(self) -> None: ...


class ExecutorOwnerActionRequired(RuntimeError):
    """The persisted executor profile cannot reconnect without owner action."""


def operation_error_from_exception(exc: Exception) -> OperationError:
    """Serialize one executor failure without erasing stable public error semantics."""
    message = str(exc).strip() or type(exc).__name__
    if isinstance(exc, ExecutorOperationFailure):
        return OperationError(code=exc.code, message=message[:1000])
    if isinstance(exc, NotImplementedError):
        return OperationError(
            code=ProtocolErrorCode.OPERATION_UNSUPPORTED.value,
            message=message[:1000],
        )
    public_error = {
        str(key): _JSON_VALUE.validate_python(to_jsonable(value))
        for key, value in tool_error_payload(exc).items()
    }
    return OperationError(
        code="operation_failed",
        message=message[:1000],
        data=public_error,
    )


class ExecutorConnection:
    """Run one bounded executor v1 delivery loop using a persisted profile."""

    def __init__(
        self,
        client: _ControlClient,
        *,
        hello_factory: HelloFactory,
        execute: CommandExecutor,
        max_concurrent_commands: int,
        runtime_policy_handler: RuntimePolicyHandler | None = None,
        endpoint_migration_handler: EndpointMigrationHandler | None = None,
        endpoint_failover_handler: EndpointFailoverHandler | None = None,
        sleep: Sleep = asyncio.sleep,
        random_value: Callable[[], float] = random.random,
        status_callback: ConnectionStatusCallback | None = None,
        poll_callback: Callable[[], None] | None = None,
        result_outbox: ExecutorResultOutbox | None = None,
    ) -> None:
        if max_concurrent_commands < 1:
            raise ValueError("max_concurrent_commands must be at least one")
        self._client = client
        self._hello_factory = hello_factory
        self._execute = execute
        self._max_concurrent_commands = max_concurrent_commands
        self._runtime_policy_handler = runtime_policy_handler
        self._endpoint_migration_handler = endpoint_migration_handler
        self._endpoint_failover_handler = endpoint_failover_handler
        self._sleep = sleep
        self._random_value = random_value
        self._status_callback = status_callback
        self._poll_callback = poll_callback
        self._result_outbox = result_outbox
        self._outbox_wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._owner_action = asyncio.Event()
        self._first_hello = asyncio.Event()
        self._owner_action_error: ExecutorOwnerActionRequired | None = None
        self._command_tasks: set[asyncio.Task[None]] = set()
        self._inventory_mutations: set[asyncio.Future[None]] = set()
        self._command_order_tails: dict[
            _CommandOrderKey, asyncio.Future[None]
        ] = {}
        self._main_task: asyncio.Task[None] | None = None
        self._restart_requested = False
        self._last_logged_state: str | None = None
        self._was_connected = False

    @classmethod
    def from_client(
        cls,
        client: ExecutorControlClient,
        *,
        hello_factory: HelloFactory,
        execute: CommandExecutor,
        max_concurrent_commands: int,
        runtime_policy_handler: RuntimePolicyHandler | None = None,
        endpoint_migration_handler: EndpointMigrationHandler | None = None,
        endpoint_failover_handler: EndpointFailoverHandler | None = None,
        status_callback: ConnectionStatusCallback | None = None,
        poll_callback: Callable[[], None] | None = None,
        result_outbox: ExecutorResultOutbox | None = None,
    ) -> ExecutorConnection:
        """Construct the normal production connection without extra abstractions."""
        return cls(
            client,
            hello_factory=hello_factory,
            execute=execute,
            max_concurrent_commands=max_concurrent_commands,
            runtime_policy_handler=runtime_policy_handler,
            endpoint_migration_handler=endpoint_migration_handler,
            endpoint_failover_handler=endpoint_failover_handler,
            status_callback=status_callback,
            poll_callback=poll_callback,
            result_outbox=result_outbox,
        )

    @property
    def owner_action_error(self) -> ExecutorOwnerActionRequired | None:
        return self._owner_action_error

    @property
    def active_command_count(self) -> int:
        return len(self._command_tasks)

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested

    def start(self) -> None:
        if self._main_task is not None:
            raise RuntimeError("executor connection is already running")
        self._report_status("reconnecting")
        self._main_task = asyncio.create_task(
            self.run_forever(), name="workgate-executor-connection"
        )

    async def wait_first_hello_or_owner_action(self) -> bool:
        """First compatible Control hello, or an owner-action failure."""
        connected = asyncio.create_task(self._first_hello.wait())
        blocked = asyncio.create_task(self._owner_action.wait())
        try:
            await asyncio.wait(
                (connected, blocked), return_when=asyncio.FIRST_COMPLETED
            )
            return connected.done() and connected.result()
        finally:
            for task in (connected, blocked):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connected, blocked, return_exceptions=True)

    async def wait_owner_action(self) -> ExecutorOwnerActionRequired:
        await self._owner_action.wait()
        assert self._owner_action_error is not None
        return self._owner_action_error

    async def run_forever(self) -> None:
        """Reconnect indefinitely until shutdown or a profile/credential failure."""
        attempt = 0
        while not self._stop.is_set() and self._owner_action_error is None:
            # Hello proves auth/protocol compatibility, not that long-poll delivery is
            # healthy enough to reset the reconnect failure streak.
            delivery_progress = asyncio.Event()
            try:
                await self._wait_for_inventory_mutations()
                hello = self._hello_factory()
                if inspect.isawaitable(hello):
                    hello = await hello
                policy = await self._client.hello(hello)
                handler = self._runtime_policy_handler
                if handler is not None:
                    if policy.runtime_update_required:
                        await self._wait_for_active_commands()
                    action = await handler(policy)
                    if action is RuntimePolicyAction.RESTART:
                        self._restart_requested = True
                        self._owner_action_error = ExecutorOwnerActionRequired(
                            "executor runtime updated; restart required"
                        )
                        self._owner_action.set()
                        break
                    if action is RuntimePolicyAction.HANDOFF:
                        # An independent native switch is pending; old process
                        # must stay quiescent, not claim owner action/success.
                        self._report_status(
                            "reconnecting", "RuntimeCutoverPending"
                        )
                        await self._stop.wait()
                        break
                    if action is RuntimePolicyAction.BLOCK:
                        self._report_status(
                            "action-required", "RuntimePolicyBlock"
                        )
                        await self._stop.wait()
                        break
                if (
                    policy.endpoint_migration is not None
                    and self._endpoint_migration_handler is not None
                ):
                    await self._wait_for_active_commands()
                    if await self._endpoint_migration_handler(
                        policy.endpoint_migration
                    ):
                        attempt = 0
                        continue
                self._report_status("connected")
                self._first_hello.set()
                await self._run_connected(
                    policy, hello=hello, delivery_progress=delivery_progress
                )
            except ExecutorResourceInventoryUnavailable as exc:
                self._report_status("reconnecting", type(exc).__name__)
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
            except (ConnectionError, TimeoutError, InterruptedError) as exc:
                self._report_status("reconnecting", type(exc).__name__)
                # A transient local I/O failure must not leave a managed
                # executor alive but permanently disconnected.
                if delivery_progress.is_set():
                    attempt = 0
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
            except ExecutorControlError as exc:
                if (
                    self._endpoint_failover_handler is not None
                    and await self._endpoint_failover_handler(exc)
                ):
                    attempt = 0
                    continue
                reconnectable = exc.retryable or exc.code in (
                    ProtocolErrorCode.EXECUTOR_OVERLOADED,
                    # Control might have restarted without this Executor's
                    # process-local hello; re-hello instead of quiescing.
                    ProtocolErrorCode.EXECUTOR_INCOMPATIBLE,
                )
                if exc.requires_owner_action or not reconnectable:
                    self._require_owner_action(exc)
                    break
                self._report_status(
                    "reconnecting", type(exc).__name__, control_error=exc
                )
                # A duplicate-poll 409 is request-level non-retryable but can be a
                # transient reconnect overlap while control's previous poll unwinds.
                if delivery_progress.is_set():
                    attempt = 0
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
            except Exception as exc:
                self._require_local_owner_action(exc)
                break

        if self._owner_action_error is not None and not self._stop.is_set():
            # Stay quiescent instead of creating a tight service-manager restart loop.
            await self._stop.wait()

    async def aclose(self) -> None:
        self._stop.set()
        main = self._main_task
        if main is not None:
            main.cancel()
            await asyncio.gather(main, return_exceptions=True)
            self._main_task = None
        tasks = tuple(self._command_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._command_tasks.clear()
        await self._client.aclose()

    async def _run_connected(
        self,
        policy: ExecutorHelloResponse,
        *,
        hello: ExecutorHelloRequest,
        delivery_progress: asyncio.Event,
    ) -> None:
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(policy, hello),
            name="workgate-executor-heartbeat",
        )
        poll = asyncio.create_task(
            self._poll_loop(policy, delivery_progress=delivery_progress),
            name="workgate-executor-poll",
        )
        owner_action = asyncio.create_task(self._owner_action.wait())
        stop = asyncio.create_task(self._stop.wait())
        watched: set[asyncio.Task[Any]] = {heartbeat, poll, owner_action, stop}
        if self._result_outbox is not None:
            watched.add(
                asyncio.create_task(
                    self._result_outbox_sender(),
                    name="workgate-executor-result-outbox-sender",
                )
            )
        try:
            done, _ = await asyncio.wait(
                watched, return_when=asyncio.FIRST_COMPLETED
            )
            if owner_action in done or stop in done:
                return
            for task in done:
                task.result()
        finally:
            for task in watched:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*watched, return_exceptions=True)

    async def _heartbeat_loop(
        self, policy: ExecutorHelloResponse, hello: ExecutorHelloRequest
    ) -> None:
        attempt = 0
        while not self._stop.is_set() and self._owner_action_error is None:
            await self._sleep(float(policy.heartbeat_interval_s))
            if self._stop.is_set() or self._owner_action_error is not None:
                return
            try:
                if await self._client.heartbeat() is not None:
                    # Leave the connected loop so existing hello/runtime policy
                    # handles upgrades after draining previously offered work.
                    return
                if hello.runtime.platform == "Windows" and (
                    gui_capability_available()
                    != (EXECUTOR_CAPABILITY_GUI in hello.capabilities)
                ):
                    # A locked/unlocked desktop can change after the initial
                    # Hello; refresh the published capability via normal Hello.
                    return
                if self._owner_action_error is None:
                    self._report_status("connected")
                attempt = 0
            except ExecutorControlError as exc:
                if not exc.retryable:
                    if self._endpoint_failover_handler is not None:
                        raise
                    self._require_owner_action(exc)
                    return
                if attempt >= 2 and self._endpoint_failover_handler is not None:
                    raise
                self._report_status(
                    "reconnecting", type(exc).__name__, control_error=exc
                )
                await self._sleep(self._retry_delay(attempt))
                attempt += 1

    async def _poll_loop(
        self,
        policy: ExecutorHelloResponse,
        *,
        delivery_progress: asyncio.Event,
    ) -> None:
        poll_reported = False
        while not self._stop.is_set() and self._owner_action_error is None:
            await self._wait_for_capacity()
            if self._stop.is_set() or self._owner_action_error is not None:
                return
            command = await self._client.poll(timeout_s=policy.poll_timeout_s)
            # A completed poll, including a normal 204/no-command response, proves
            # the delivery path is making progress and may reset reconnect backoff.
            delivery_progress.set()
            if (
                not poll_reported
                and self._poll_callback is not None
                and self._owner_action_error is None
            ):
                try:
                    self._poll_callback()
                    poll_reported = True
                except Exception as exc:
                    with suppress(Exception):
                        logger.warning(
                            "executor poll status write failed: error=%s",
                            type(exc).__name__,
                        )
            if command is None:
                continue
            predecessor: asyncio.Future[None] | None = None
            completion: asyncio.Future[None] | None = None
            inventory_completion: asyncio.Future[None] | None = None
            order_key = _command_order_key(command)
            if order_key is not None:
                predecessor = self._command_order_tails.get(order_key)
                completion = asyncio.get_running_loop().create_future()
                self._command_order_tails[order_key] = completion
            if _affects_reconnect_inventory(command):
                inventory_completion = (
                    asyncio.get_running_loop().create_future()
                )
                self._inventory_mutations.add(inventory_completion)
            task = asyncio.create_task(
                self._run_command_ordered(
                    command,
                    order_key=order_key,
                    predecessor=predecessor,
                    completion=completion,
                    inventory_completion=inventory_completion,
                ),
                name=f"workgate-executor-command-{command.id}",
            )
            self._command_tasks.add(task)
            task.add_done_callback(self._command_tasks.discard)

    async def _wait_for_inventory_mutations(self) -> None:
        while self._inventory_mutations:
            pending = tuple(self._inventory_mutations)
            await asyncio.gather(
                *(asyncio.shield(completion) for completion in pending)
            )

    async def _wait_for_active_commands(self) -> None:
        """Wait for previously offered commands before mutating this runtime."""
        while self._command_tasks:
            done, _ = await asyncio.wait(
                tuple(self._command_tasks), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()

    async def _wait_for_capacity(self) -> None:
        while len(self._command_tasks) >= self._max_concurrent_commands:
            done, _ = await asyncio.wait(
                self._command_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                # Command tasks convert ordinary handler failures into results. Only
                # cancellation or an implementation defect can escape here.
                task.result()

    async def _run_command_ordered(
        self,
        command: ExecutorCommand,
        *,
        order_key: _CommandOrderKey | None,
        predecessor: asyncio.Future[None] | None,
        completion: asyncio.Future[None] | None,
        inventory_completion: asyncio.Future[None] | None,
    ) -> None:
        """Preserve offer order for narrow session/transfer mutation chains."""
        try:
            if predecessor is not None:
                await asyncio.shield(predecessor)
            await self._run_command(
                command, inventory_completion=inventory_completion
            )
        finally:
            if completion is not None and not completion.done():
                completion.set_result(None)
            if (
                order_key is not None
                and completion is not None
                and self._command_order_tails.get(order_key) is completion
            ):
                self._command_order_tails.pop(order_key, None)

    async def _run_command(
        self,
        command: ExecutorCommand,
        *,
        inventory_completion: asyncio.Future[None] | None,
    ) -> None:
        started_at = time.monotonic()
        try:
            try:
                value = await self._execute_command(command)
                result = ExecutorResult(
                    id=command.id,
                    ok=True,
                    result=_JSON_VALUE.validate_python(to_jsonable(value)),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = ExecutorResult(
                    id=command.id,
                    ok=False,
                    error=operation_error_from_exception(exc),
                )
        finally:
            if (
                inventory_completion is not None
                and not inventory_completion.done()
            ):
                inventory_completion.set_result(None)
                self._inventory_mutations.discard(inventory_completion)
        execution_s = time.monotonic() - started_at
        # Config apply restarts its own runtime only after result submission ACK;
        # never send its result asynchronously ahead of that restart handshake.
        if self._result_outbox is not None and command.op != "ui.config.apply":
            save = asyncio.create_task(
                asyncio.to_thread(self._result_outbox.enqueue, result)
            )
            # A cancelled command must not cancel an already running disk write.
            save.add_done_callback(self._outbox_saved)
            try:
                await asyncio.shield(save)
            except OSError, ResultOutboxFullError:
                # Disk full / outbox at capacity: retain existing blocking delivery
                # semantics rather than discarding an executed operation's result.
                logger.warning(
                    "Executor result outbox unavailable; using direct delivery"
                )
            else:
                logger.debug(
                    "Executor result spooled (execution_s=%.3f)", execution_s
                )
                return
        delivered = await self._submit_result_until_terminal(result)
        revision = command.args.get("revision")
        if (
            delivered
            and result.ok
            and command.op == "ui.config.apply"
            and result.result == {"status": "queued"}
            and isinstance(revision, str)
        ):
            from workgate_core.supervisor import request_restart

            await asyncio.to_thread(request_restart, revision)

    def _outbox_saved(self, task: asyncio.Task[object]) -> None:
        try:
            task.result()
        except Exception:
            return  # The awaiting command handles persistence failures.
        self._outbox_wake.set()

    async def _result_outbox_sender(self) -> None:
        """Replay durable results independently of the command execution slots."""
        store = self._result_outbox
        if store is None:
            return
        while not self._stop.is_set() and self._owner_action_error is None:
            # Clear before examining disk, so enqueue cannot lose a wake-up.
            self._outbox_wake.clear()
            try:
                path = await asyncio.to_thread(store.oldest)
            except OSError:
                logger.warning("Executor result outbox listing failed")
                await self._sleep(1.0)
                continue
            if path is None:
                await self._outbox_wake.wait()
                continue
            try:
                result = await asyncio.to_thread(store.read, path)
            except OSError, ValueError:
                # Quarantine corrupted entries, keeping their private contents
                # available for repair without blocking every later result.
                logger.warning("Executor result outbox entry unreadable")
                try:
                    await asyncio.to_thread(store.quarantine, path)
                except OSError:
                    await self._sleep(1.0)
                continue
            delivered = await self._submit_result_until_terminal(result)
            if delivered or (
                not self._stop.is_set() and self._owner_action_error is None
            ):
                # UNKNOWN_COMMAND means the old Control request expired/restarted.
                # It is terminal and must not block all subsequent results.
                try:
                    await asyncio.to_thread(store.remove, path)
                except OSError:
                    # A failed unlink is retried after reconnect/next iteration.
                    logger.warning("Executor result outbox cleanup failed")
                    await self._sleep(1.0)

    async def _execute_command(self, command: ExecutorCommand) -> Any:
        if inspect.iscoroutinefunction(self._execute):
            return await self._execute(command)
        value = await asyncio.to_thread(self._execute, command)
        if inspect.isawaitable(value):
            return await value
        return value

    async def _submit_result_until_terminal(
        self, result: ExecutorResult
    ) -> bool:
        attempt = 0
        reported_oversize = False
        while not self._stop.is_set() and self._owner_action_error is None:
            try:
                await self._client.submit_result(result)
                return True
            except ExecutorControlError as exc:
                if exc.code is ProtocolErrorCode.UNKNOWN_COMMAND:
                    return False
                if exc.status_code == 413 and not reported_oversize:
                    # A proxy rejected the large result before Control saw it.
                    # Deliver a small failure for the *same* command instead
                    # of stranding its caller and the entire Executor.
                    result = ExecutorResult(
                        id=result.id,
                        ok=False,
                        error=OperationError(
                            code="result_upload_rejected",
                            message=(
                                "Executor result upload rejected (HTTP 413); "
                                "check reverse-proxy request body size "
                                "(nginx client_max_body_size)"
                            ),
                        ),
                    )
                    reported_oversize = True
                    continue
                if not exc.retryable:
                    self._require_owner_action(exc)
                    return False
                await self._sleep(self._retry_delay(attempt))
                attempt += 1
        return False

    def _require_owner_action(self, exc: ExecutorControlError) -> None:
        if self._owner_action_error is not None:
            return
        code = (
            exc.code.value
            if exc.code is not None
            else "control_rejected_request"
        )
        self._owner_action_error = ExecutorOwnerActionRequired(
            f"executor connection requires owner action: {code}"
        )
        self._report_status("action-required", code)
        self._owner_action.set()

    def _require_local_owner_action(self, exc: Exception) -> None:
        if self._owner_action_error is not None:
            return
        message = str(exc).strip() or type(exc).__name__
        self._owner_action_error = ExecutorOwnerActionRequired(
            "executor connection failed locally: "
            f"{type(exc).__name__}: {message[:500]}"
        )
        self._report_status("action-required", type(exc).__name__)
        self._owner_action.set()

    def _report_status(
        self,
        phase: ConnectionPhase,
        error_class: str | None = None,
        *,
        control_error: ExecutorControlError | None = None,
    ) -> None:
        # Log each connection phase once, even if retry error classes change.
        state = (
            "connecting"
            if phase == "reconnecting"
            and not self._was_connected
            and error_class is None
            else phase
        )
        if state != self._last_logged_state:
            self._last_logged_state = state
            # Only known internal error codes/classes; never exception messages.
            reason = (
                error_class
                if error_class
                and error_class.isascii()
                and error_class.isidentifier()
                else "unknown"
            )
            with suppress(Exception):
                if phase == "connected":
                    logger.info(
                        "executor connection %s",
                        "recovered" if self._was_connected else "established",
                    )
                elif phase == "action-required":
                    logger.error("executor requires owner action: %s", reason)
                elif error_class is not None or self._was_connected:
                    if control_error is None:
                        logger.warning("executor reconnecting: %s", reason)
                    else:
                        kind = control_error.request_kind
                        if kind not in {
                            "hello",
                            "heartbeat",
                            "poll",
                            "result",
                            "validate",
                        }:
                            kind = "unknown"
                        # Exception class is enough to distinguish proxy,
                        # connect, and read failures without leaking request data.
                        transport = control_error.transport_error
                        if transport not in {
                            "ConnectError",
                            "ConnectTimeout",
                            "ReadError",
                            "ReadTimeout",
                            "WriteError",
                            "WriteTimeout",
                            "PoolTimeout",
                            "ProxyError",
                            "RemoteProtocolError",
                            "LocalProtocolError",
                        }:
                            transport = "none"
                        logger.warning(
                            "executor reconnecting: %s request=%s http=%s code=%s transport=%s",
                            reason,
                            kind,
                            control_error.status_code
                            if control_error.status_code is not None
                            else "unknown",
                            control_error.code.value
                            if control_error.code
                            else "none",
                            transport,
                        )
                else:
                    logger.info("executor connecting")
            if phase == "connected":
                self._was_connected = True

        callback = self._status_callback
        if callback is not None:
            try:
                callback(phase, error_class)
            except Exception as exc:
                # Status is advisory. Keep reconnecting even if its private
                # diagnostic file cannot be written, and never log exception
                # text (which can contain private state paths or credentials).
                with suppress(Exception):
                    logger.warning(
                        "executor connection status write failed: phase=%s error=%s",
                        phase,
                        type(exc).__name__,
                    )

    def _retry_delay(self, attempt: int) -> float:
        return executor_retry_delay(attempt, self._random_value())
