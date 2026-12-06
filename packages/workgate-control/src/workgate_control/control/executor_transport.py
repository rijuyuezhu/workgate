"""Ephemeral ordinary-RPC coordination for executor protocol v1."""

import asyncio
import contextlib
import hmac
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from pydantic import JsonValue

from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import executor_credential_matches
from workgate_protocol.protocol.endpoint_migration import (
    EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION,
    ExecutorEndpointMigrationOffer,
    ExecutorEndpointProofRequest,
    ExecutorEndpointProofResponse,
    endpoint_identity_proof,
    https_origin,
    valid_proof_field,
)
from workgate_protocol.protocol.errors import ProtocolError, ProtocolErrorCode
from workgate_protocol.protocol.executor import (
    ExecutorCommand,
    ExecutorHeartbeatResponse,
    ExecutorHelloRequest,
    ExecutorHelloResponse,
    ExecutorResult,
)
from workgate_protocol.protocol.ids import new_command_id

from .state import ControlState, ExecutorTrustRecord

_LAST_SEEN_PERSIST_INTERVAL_S = 60.0

logger = logging.getLogger(__name__)


class ExecutorTransportError(RuntimeError):
    """One stable executor-protocol failure raised by the control transport."""

    def __init__(
        self,
        code: ProtocolErrorCode,
        message: str,
        *,
        delivery_state: Literal["queued", "offered"] | None = None,
    ) -> None:
        super().__init__(message)
        self.error = ProtocolError(code=code, message=message)
        self.delivery_state = delivery_state


class ExecutorTransportClosedError(RuntimeError):
    """Raised in pending callers when the process-local transport shuts down."""


def abandoned_command_was_offered(exc: BaseException) -> bool:
    """Return whether an interrupted call had crossed irreversible offer."""
    state = getattr(exc, "delivery_state", None)
    if state is None:
        state = getattr(exc, "_workgate_executor_delivery_state", None)
    return state == "offered"


@dataclass
class _PendingCommand:
    command: ExecutorCommand
    future: asyncio.Future[ExecutorResult]
    state: Literal["queued", "offered"] = "queued"
    enqueued_at: float = 0.0
    offered_at: float | None = None
    offered: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _ExecutorChannel:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    queue: deque[str] = field(default_factory=deque)
    pending: dict[str, _PendingCommand] = field(default_factory=dict)
    poll_token: object | None = None
    last_activity: float | None = None
    last_seen_at: float | None = None
    last_seen_persisted: float | None = None
    last_seen_persisted_at: float | None = None
    hello: ExecutorHelloRequest | None = None


class ExecutorTransport:
    """Own bounded process-local executor queues, presence, polls, and Futures."""

    def __init__(
        self,
        control_state: ControlState,
        *,
        max_pending_commands: int,
        heartbeat_interval_s: int = 15,
        offline_after_s: int = 60,
        poll_timeout_s: int = 25,
        executor_migration_url: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if max_pending_commands < 1:
            raise ValueError("max_pending_commands must be positive")
        if heartbeat_interval_s < 1 or poll_timeout_s < 1:
            raise ValueError("executor transport timing must be positive")
        if offline_after_s <= heartbeat_interval_s:
            raise ValueError("offline_after_s must exceed heartbeat_interval_s")
        self._control_state = control_state
        self._max_pending_commands = max_pending_commands
        self._heartbeat_interval_s = heartbeat_interval_s
        self._offline_after_s = offline_after_s
        self._poll_timeout_s = poll_timeout_s
        self._executor_migration_url = (
            https_origin(executor_migration_url)
            if executor_migration_url
            else None
        )
        self._clock = clock
        self._wall_clock = wall_clock
        self._channels: dict[str, _ExecutorChannel] = {}
        self._authenticated_proof_callback: (
            Callable[[str, str], Awaitable[None]] | None
        ) = None
        self._authenticated_hello_callback: (
            Callable[[str, str], Awaitable[None]] | None
        ) = None
        self._executor_invalidated_callback: (
            Callable[[str], Awaitable[None]] | None
        ) = None
        self._started = False
        self._closed = False

    def set_authenticated_proof_callback(
        self, callback: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        """Observe a bearer that completed an auth-only proof or full hello."""
        self._authenticated_proof_callback = callback

    def set_authenticated_hello_callback(
        self, callback: Callable[[str, str], Awaitable[None]] | None
    ) -> None:
        """Observe one successful full reconnect hello after presence publication."""
        self._authenticated_hello_callback = callback

    def set_executor_invalidated_callback(
        self, callback: Callable[[str], Awaitable[None]] | None
    ) -> None:
        """Observe revoke/replacement after trust mutation commits."""
        self._executor_invalidated_callback = callback

    def start(self) -> None:
        """Open this process-local coordination owner after durable state is loaded."""
        if self._closed:
            raise RuntimeError(
                "ExecutorTransport cannot be restarted after close"
            )
        self._started = True

    async def aclose(self) -> None:
        """Interrupt ordinary RPC waiters and polls without persisting live state."""
        if self._closed:
            return
        self._closed = True
        self._started = False
        for executor_id, channel in tuple(self._channels.items()):
            async with channel.lock:
                self._persist_last_seen(executor_id, channel, self._clock())
                self._interrupt_channel(
                    channel,
                    ExecutorTransportClosedError("executor transport closed"),
                )
                channel.wake.set()

    def _require_running(self) -> None:
        if self._closed or not self._started:
            raise RuntimeError("ExecutorTransport is not running")

    def _channel(self, executor_id: str) -> _ExecutorChannel:
        channel = self._channels.get(executor_id)
        if channel is None:
            channel = _ExecutorChannel()
            self._channels[executor_id] = channel
        return channel

    def _authenticate(self, credential: str) -> ExecutorTrustRecord:
        records = self._control_state.snapshot_executors()
        for record in records.values():
            if not executor_credential_matches(
                credential, record.credential_verifier
            ):
                continue
            if record.revoked_at is not None:
                raise ExecutorTransportError(
                    ProtocolErrorCode.EXECUTOR_REVOKED,
                    "executor credential has been revoked",
                )
            return record
        raise ExecutorTransportError(
            ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
            "executor credential is not recognized",
        )

    def _reauthenticate(self, executor_id: str, credential: str) -> None:
        record = self._control_state.snapshot_executors().get(executor_id)
        if record is None or not executor_credential_matches(
            credential, record.credential_verifier
        ):
            raise ExecutorTransportError(
                ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                "executor credential is not current",
            )
        if record.revoked_at is not None:
            raise ExecutorTransportError(
                ProtocolErrorCode.EXECUTOR_REVOKED,
                "executor credential has been revoked",
            )

    def _require_target_trusted(self, executor_id: str) -> None:
        record = self._control_state.snapshot_executors().get(executor_id)
        if record is None:
            raise ExecutorTransportError(
                ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                "executor is not trusted",
            )
        if record.revoked_at is not None:
            raise ExecutorTransportError(
                ProtocolErrorCode.EXECUTOR_REVOKED,
                "executor credential has been revoked",
            )

    def _persist_last_seen(
        self, executor_id: str, channel: _ExecutorChannel, now: float
    ) -> None:
        seen_at = channel.last_seen_at
        if seen_at is None or seen_at == channel.last_seen_persisted:
            return
        record = self._control_state.snapshot_executors().get(executor_id)
        if record is None or record.revoked_at is not None:
            return  # A revoked or replaced bearer cannot mutate durable state.
        try:
            channel.last_seen_persisted = (
                self._control_state.record_executor_last_seen(
                    executor_id, seen_at=seen_at
                )
            )
            channel.last_seen_persisted_at = now
        except OSError:
            # Presence must remain usable even when diagnostic writes fail.
            # Keep the dirty timestamp to retry on the next authenticated touch.
            logger.warning("Failed to persist Executor last-seen timestamp")

    def _touch(self, executor_id: str, channel: _ExecutorChannel) -> None:
        now = self._clock()
        channel.last_activity = now
        wall_time = self._wall_clock()
        if not math.isfinite(wall_time) or wall_time < 0:
            return  # No invalid wall-clock value ever enters the durable registry.
        channel.last_seen_at = max(channel.last_seen_at or 0.0, wall_time)
        if (
            channel.last_seen_persisted_at is None
            or now - channel.last_seen_persisted_at
            >= _LAST_SEEN_PERSIST_INTERVAL_S
        ):
            self._persist_last_seen(executor_id, channel, now)

    def _is_online(self, channel: _ExecutorChannel) -> bool:
        last_activity = channel.last_activity
        return (
            last_activity is not None
            and self._clock() - last_activity <= self._offline_after_s
        )

    @staticmethod
    def _runtime_compatible(channel: _ExecutorChannel) -> bool:
        return (
            channel.hello is not None
            and channel.hello.runtime.workgate_version == __version__
        )

    @staticmethod
    def _runtime_incompatible_error(
        *,
        delivery_state: Literal["queued", "offered"] | None = None,
    ) -> ExecutorTransportError:
        return ExecutorTransportError(
            ProtocolErrorCode.EXECUTOR_INCOMPATIBLE,
            f"executor runtime must match Workgate {__version__}",
            delivery_state=delivery_state,
        )

    @classmethod
    def _require_runtime_compatible(cls, channel: _ExecutorChannel) -> None:
        if not cls._runtime_compatible(channel):
            raise cls._runtime_incompatible_error()

    @classmethod
    def _interrupt_queued_incompatible(cls, channel: _ExecutorChannel) -> None:
        queued = tuple(channel.queue)
        channel.queue.clear()
        for command_id in queued:
            pending = channel.pending.get(command_id)
            if pending is None or pending.state != "queued":
                continue
            channel.pending.pop(command_id, None)
            if not pending.future.done():
                pending.future.set_exception(
                    cls._runtime_incompatible_error(delivery_state="queued")
                )

    def _migration_offer_for_hello(
        self,
        executor_id: str,
        request: ExecutorHelloRequest,
        *,
        runtime_update_required: bool,
    ) -> ExecutorEndpointMigrationOffer | None:
        target = self._executor_migration_url
        if (
            target is None
            or runtime_update_required
            or not request.endpoint_migration_ready
            or EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION
            not in request.capabilities
            or request.connected_control_url is None
        ):
            return None
        try:
            connected = https_origin(request.connected_control_url)
        except ValueError:
            return None
        if connected == target:
            return None
        return ExecutorEndpointMigrationOffer(
            target=target, executor_id=executor_id
        )

    def endpoint_proof(
        self, request: ExecutorEndpointProofRequest
    ) -> ExecutorEndpointProofResponse:
        """Verify an executor's identity proof and return control's mutual proof."""
        self._require_running()
        target = self._executor_migration_url
        if (
            target is None
            or request.origin != target
            or not valid_proof_field(request.nonce)
            or not valid_proof_field(request.proof)
        ):
            raise ExecutorTransportError(
                ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                "executor endpoint verification rejected",
            )
        record = self._control_state.snapshot_executors().get(
            request.executor_id
        )
        if record is None or record.revoked_at is not None:
            raise ExecutorTransportError(
                ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                "executor endpoint verification rejected",
            )
        expected = endpoint_identity_proof(
            record.credential_verifier,
            record.executor_id,
            request.origin,
            request.nonce,
            "executor",
        )
        if not hmac.compare_digest(request.proof, expected):
            raise ExecutorTransportError(
                ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                "executor endpoint verification rejected",
            )
        control_proof = endpoint_identity_proof(
            record.credential_verifier,
            record.executor_id,
            request.origin,
            request.nonce,
            "control",
        )
        return ExecutorEndpointProofResponse(proof=control_proof)

    async def hello(
        self, credential: str, request: ExecutorHelloRequest
    ) -> ExecutorHelloResponse:
        """Authenticate reconnect state and publish one complete live inventory."""
        self._require_running()
        record = self._authenticate(credential)
        channel = self._channel(record.executor_id)
        async with channel.lock:
            self._reauthenticate(record.executor_id, credential)
            # A fresh hello establishes a new live connection attempt. An older
            # delivery poll can outlive its external HTTP client on some hosted
            # runtimes, so invalidate that process-local waiter without adding
            # any protocol generation/instance identity. The old poll observes
            # the token mismatch before offering work and exits.
            if channel.poll_token is not None:
                channel.poll_token = None
                channel.wake.set()
            channel.hello = request
            if request.runtime.workgate_version != __version__:
                self._interrupt_queued_incompatible(channel)
            self._touch(record.executor_id, channel)
        proof_callback = self._authenticated_proof_callback
        if proof_callback is not None:
            await proof_callback(record.executor_id, credential)
        hello_callback = self._authenticated_hello_callback
        if hello_callback is not None:
            await hello_callback(record.executor_id, credential)
        runtime_update_required = (
            request.runtime.workgate_version != __version__
        )
        migration_offer = self._migration_offer_for_hello(
            record.executor_id,
            request,
            runtime_update_required=runtime_update_required,
        )
        return ExecutorHelloResponse(
            heartbeat_interval_s=self._heartbeat_interval_s,
            offline_after_s=self._offline_after_s,
            poll_timeout_s=self._poll_timeout_s,
            required_workgate_version=__version__,
            runtime_update_required=runtime_update_required,
            endpoint_migration=migration_offer,
        )

    def authenticate_live_bearer(self, credential: str) -> str:
        """Authenticate the current executor bearer without touching live presence."""
        self._require_running()
        record = self._authenticate(credential)
        self._reauthenticate(record.executor_id, credential)
        return record.executor_id

    async def validate(self, credential: str) -> None:
        """Authenticate one bearer without publishing executor presence or inventory."""
        executor_id = self.authenticate_live_bearer(credential)
        callback = self._authenticated_proof_callback
        if callback is not None:
            await callback(executor_id, credential)

    async def heartbeat(
        self, credential: str
    ) -> ExecutorHeartbeatResponse | None:
        """Refresh presence and signal a new hello after Control changes."""
        self._require_running()
        record = self._authenticate(credential)
        channel = self._channel(record.executor_id)
        async with channel.lock:
            self._reauthenticate(record.executor_id, credential)
            self._touch(record.executor_id, channel)
            if (
                channel.hello is None
                or channel.hello.runtime.workgate_version != __version__
                or (
                    self._migration_offer_for_hello(
                        record.executor_id,
                        channel.hello,
                        runtime_update_required=False,
                    )
                    is not None
                )
            ):
                return ExecutorHeartbeatResponse(
                    required_workgate_version=__version__
                )
            return None

    async def poll(self, credential: str) -> ExecutorCommand | None:
        """Long-poll for at most one command, marking it offered exactly once."""
        self._require_running()
        record = self._authenticate(credential)
        executor_id = record.executor_id
        channel = self._channel(executor_id)
        poll_token = object()
        async with channel.lock:
            self._reauthenticate(executor_id, credential)
            self._require_runtime_compatible(channel)
            if channel.poll_token is not None:
                raise ExecutorTransportError(
                    ProtocolErrorCode.EXECUTOR_OVERLOADED,
                    "executor already has an active delivery poll",
                )
            channel.poll_token = poll_token
            self._touch(executor_id, channel)

        deadline = self._clock() + self._poll_timeout_s
        try:
            while True:
                async with channel.lock:
                    if channel.poll_token is not poll_token:
                        return None
                    self._require_running()
                    self._reauthenticate(executor_id, credential)
                    self._touch(executor_id, channel)
                    command = self._offer_next(channel)
                    if command is not None:
                        return command
                    channel.wake.clear()
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        return None
                try:
                    await asyncio.wait_for(
                        channel.wake.wait(), timeout=remaining
                    )
                except TimeoutError:
                    return None
        finally:
            async with channel.lock:
                if channel.poll_token is poll_token:
                    channel.poll_token = None

    def _offer_next(self, channel: _ExecutorChannel) -> ExecutorCommand | None:
        while channel.queue:
            command_id = channel.queue.popleft()
            pending = channel.pending.get(command_id)
            if pending is None or pending.state != "queued":
                continue
            pending.state = "offered"
            pending.offered_at = self._clock()
            pending.offered.set()
            logger.debug(
                "Executor RPC dequeued (queue_wait_s=%.3f)",
                max(0.0, pending.offered_at - pending.enqueued_at),
            )
            return pending.command
        return None

    async def call(
        self,
        executor_id: str,
        op: str,
        args: Mapping[str, JsonValue] | None = None,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
        queue_timeout_s: float | None = None,
    ) -> ExecutorResult:
        """Queue an ordinary command; optional queue budget excludes execution/ACK."""
        self._require_running()
        channel = self._channel(executor_id)
        async with channel.lock:
            self._require_target_trusted(executor_id)
            if not self._is_online(channel):
                raise ExecutorTransportError(
                    ProtocolErrorCode.EXECUTOR_OFFLINE,
                    "executor is offline",
                )
            self._require_runtime_compatible(channel)
            if len(channel.pending) >= self._max_pending_commands:
                raise ExecutorTransportError(
                    ProtocolErrorCode.EXECUTOR_OVERLOADED,
                    "executor command capacity is full",
                )
            command = ExecutorCommand(
                id=new_command_id(),
                op=op,
                session_id=session_id,
                args=dict(args or {}),
            )
            future = asyncio.get_running_loop().create_future()
            pending = _PendingCommand(
                command=command, future=future, enqueued_at=self._clock()
            )
            channel.pending[command.id] = pending
            channel.queue.append(command.id)
            channel.wake.set()

        try:
            if queue_timeout_s is not None:
                async with asyncio.timeout(queue_timeout_s):
                    await pending.offered.wait()
            waiter = asyncio.shield(future)
            if timeout_s is None:
                return await waiter
            async with asyncio.timeout(timeout_s):
                return await waiter
        except (asyncio.CancelledError, TimeoutError) as exc:
            state = await self._abandon(executor_id, command.id)
            cast(Any, exc)._workgate_executor_delivery_state = state
            raise

    async def _abandon(
        self, executor_id: str, command_id: str
    ) -> Literal["queued", "offered"] | None:
        channel = self._channels.get(executor_id)
        if channel is None:
            return None
        async with channel.lock:
            pending = channel.pending.pop(command_id, None)
            if pending is None:
                return None
            state = pending.state
            if pending.state == "queued":
                with contextlib.suppress(ValueError):
                    channel.queue.remove(command_id)
            if not pending.future.done():
                pending.future.cancel()
            return state

    async def submit_result(
        self, credential: str, result: ExecutorResult
    ) -> None:
        """Accept a result only for this current bearer and one live offered ID."""
        self._require_running()
        record = self._authenticate(credential)
        channel = self._channel(record.executor_id)
        async with channel.lock:
            self._reauthenticate(record.executor_id, credential)
            self._touch(record.executor_id, channel)
            pending = channel.pending.get(result.id)
            if pending is None or pending.state != "offered":
                raise ExecutorTransportError(
                    ProtocolErrorCode.UNKNOWN_COMMAND,
                    "command is not awaiting a result",
                )
            channel.pending.pop(result.id, None)
            now = self._clock()
            logger.debug(
                "Executor RPC result accepted (queue_wait_s=%.3f, "
                "offered_to_result_s=%.3f, end_to_end_s=%.3f)",
                max(
                    0.0,
                    (
                        pending.offered_at
                        if pending.offered_at is not None
                        else now
                    )
                    - pending.enqueued_at,
                ),
                max(
                    0.0,
                    now
                    - (
                        pending.offered_at
                        if pending.offered_at is not None
                        else now
                    ),
                ),
                max(0.0, now - pending.enqueued_at),
            )
            if not pending.future.done():
                pending.future.set_result(result)

    async def is_online(self, executor_id: str) -> bool:
        """Return process-local presence derived from recent authenticated activity."""
        channel = self._channels.get(executor_id)
        if channel is None:
            return False
        async with channel.lock:
            return self._is_online(channel)

    async def pending_count(self, executor_id: str) -> int:
        """Return retained queued plus offered/result correlations for diagnostics."""
        channel = self._channels.get(executor_id)
        if channel is None:
            return 0
        async with channel.lock:
            return len(channel.pending)

    async def command_status(self, executor_id: str) -> tuple[int, int, int]:
        """Return queued, offered, and maximum retained command counts."""
        channel = self._channels.get(executor_id)
        if channel is None:
            return (0, 0, self._max_pending_commands)
        async with channel.lock:
            queued = sum(
                item.state == "queued" for item in channel.pending.values()
            )
            offered = sum(
                item.state == "offered" for item in channel.pending.values()
            )
            return (queued, offered, self._max_pending_commands)

    async def reset_queued(self, executor_id: str) -> tuple[int, int]:
        """Cancel queued commands while preserving already-offered operations."""
        self._require_running()
        channel = self._channel(executor_id)
        async with channel.lock:
            self._require_target_trusted(executor_id)
            queued_ids = tuple(
                command_id
                for command_id, item in channel.pending.items()
                if item.state == "queued"
            )
            for command_id in queued_ids:
                pending = channel.pending.pop(command_id, None)
                if pending is None:
                    continue
                with contextlib.suppress(ValueError):
                    channel.queue.remove(command_id)
                if not pending.future.done():
                    pending.future.set_exception(
                        ExecutorTransportError(
                            ProtocolErrorCode.EXECUTOR_RESET,
                            "queued executor command was reset by an owner action",
                            delivery_state="queued",
                        )
                    )
            offered = sum(
                item.state == "offered" for item in channel.pending.values()
            )
            return (len(queued_ids), offered)

    async def inventory(self, executor_id: str) -> ExecutorHelloRequest | None:
        """Return the latest complete process-local reconnect inventory."""
        channel = self._channels.get(executor_id)
        if channel is None:
            return None
        async with channel.lock:
            return channel.hello

    async def last_seen_at(self, executor_id: str) -> float | None:
        """Return the latest known contact, even after Control restart."""
        retained = self._control_state.snapshot_executors().get(executor_id)
        persisted = retained.last_seen_at if retained is not None else None
        channel = self._channels.get(executor_id)
        if channel is None:
            return persisted
        async with channel.lock:
            return (
                max(persisted or 0.0, channel.last_seen_at or 0.0)
                if (persisted is not None or channel.last_seen_at is not None)
                else None
            )

    async def rename_executor(
        self, executor_id: str, *, name: str
    ) -> ExecutorTrustRecord:
        """Persist a display-name mutation under the executor handoff lock."""
        self._require_running()
        channel = self._channel(executor_id)
        async with channel.lock:
            return self._control_state.rename_executor(executor_id, name=name)

    async def revoke_executor(
        self, executor_id: str, *, revoked_at: float
    ) -> ExecutorTrustRecord:
        """Persist revocation under the same handoff lock and fence queued work."""
        self._require_running()
        channel = self._channel(executor_id)
        async with channel.lock:
            record = self._control_state.revoke_executor(
                executor_id, revoked_at=revoked_at
            )
            self._interrupt_channel(
                channel,
                ExecutorTransportError(
                    ProtocolErrorCode.EXECUTOR_REVOKED,
                    "executor credential has been revoked",
                ),
            )
            channel.last_activity = None
            channel.hello = None
            channel.wake.set()
        callback = self._executor_invalidated_callback
        if callback is not None:
            await callback(record.executor_id)
        return record

    async def replace_executor(self, record: ExecutorTrustRecord) -> None:
        """Replace trust under the handoff lock and interrupt old live correlations."""
        self._require_running()
        channel = self._channel(record.executor_id)
        async with channel.lock:
            self._control_state.put_executor(record)
            self._interrupt_channel(
                channel,
                ExecutorTransportError(
                    ProtocolErrorCode.UNAUTHORIZED_EXECUTOR,
                    "executor credential was replaced",
                ),
            )
            channel.last_activity = None
            channel.hello = None
            channel.last_seen_at = None
            channel.last_seen_persisted = None
            channel.last_seen_persisted_at = None
            channel.wake.set()
        callback = self._executor_invalidated_callback
        if callback is not None:
            await callback(record.executor_id)

    @staticmethod
    def _interrupt_channel(
        channel: _ExecutorChannel, exc: BaseException
    ) -> None:
        channel.queue.clear()
        pending = tuple(channel.pending.values())
        channel.pending.clear()
        for item in pending:
            if not item.future.done():
                pending_exc = exc
                if isinstance(exc, ExecutorTransportError):
                    pending_exc = ExecutorTransportError(
                        exc.error.code,
                        str(exc),
                        delivery_state=item.state,
                    )
                item.future.set_exception(pending_exc)
