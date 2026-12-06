"""Control authority for final shared executor sessions."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Literal

from pydantic import JsonValue, TypeAdapter

from workgate_core.version import __version__
from workgate_protocol.errors import (
    BrowserUnavailableError,
    GuiUnavailableError,
    PublicToolRuntimeError,
    exception_from_tool_error,
)
from workgate_protocol.protocol.executor import (
    EXECUTOR_CAPABILITY_BROWSER,
    EXECUTOR_CAPABILITY_GUI,
    EXECUTOR_CAPABILITY_SESSIONS,
    SESSION_CHANGE_WORKDIR_OP,
    SESSION_CREATE_OP,
    SESSION_LOOKUP_OP,
    SESSION_TERMINATE_OP,
    ExecutorResult,
    SessionInventorySummary,
)
from workgate_protocol.protocol.ids import SessionId, new_session_id

from .executor_transport import (
    ExecutorTransport,
    ExecutorTransportError,
    abandoned_command_was_offered,
)
from .state import ControlSessionRecord, ControlState, ExecutorTrustRecord

_CREATE_ABSENT = "session_create_absent"
_CREATE_UNCONFIRMED = "session_create_unconfirmed"
_LOOKUP_TIMEOUT_S = 2.0
_ACTIVE_SESSION_WINDOW_S = 5 * 60 * 60
_RETENTION_SWEEP_BATCH_SIZE = 32
_BROWSER_TOOL_NAMES = frozenset(
    {"browser_session", "browser_snapshot", "browser_act", "browser_run_script"}
)
_GUI_TOOL_NAMES = frozenset({"gui_list", "gui_state", "gui_action"})

logger = logging.getLogger(__name__)

SessionAvailability = Literal[
    "creating",
    "available",
    "executor_offline",
    "missing_on_executor",
    "terminating",
    "ended",
]


class ControlSessionCoordinator:
    """Linearize session lifecycle intent with executor command admission."""

    def __init__(
        self,
        state: ControlState,
        transport: ExecutorTransport,
        *,
        max_agent_sessions: int | None = None,
        agent_session_retention_s: int = 0,
        task_session_admitter: Callable[[ControlSessionRecord], None]
        | None = None,
        implicit_task_creator: Callable[
            [ControlSessionRecord], ControlSessionRecord
        ]
        | None = None,
        implicit_task_discarder: Callable[[str], None] | None = None,
        task_session_discarder: Callable[[ControlSessionRecord], None]
        | None = None,
        clock=time.time,
    ) -> None:
        self._state = state
        self._transport = transport
        self._max_agent_sessions = max_agent_sessions
        self._agent_session_retention_s = max(0, agent_session_retention_s)
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._capacity_lock = asyncio.Lock()
        self._retention_scan_offset = 0
        self._reconcile_tasks: set[asyncio.Task[None]] = set()
        self._missing_by_executor: dict[str, dict[str, float]] = {}
        self._activity_by_session: dict[str, float] = {}
        self._task_session_admitter = task_session_admitter
        self._implicit_task_creator = implicit_task_creator
        self._implicit_task_discarder = implicit_task_discarder
        self._task_session_discarder = task_session_discarder
        self._auto_cleanup_blocked: Callable[[str], Awaitable[bool]] | None = (
            None
        )
        self._before_terminate: Callable[[str], Awaitable[list[str]]] | None = (
            None
        )

    def set_control_resource_hooks(
        self,
        *,
        auto_cleanup_blocked: Callable[[str], Awaitable[bool]],
        before_terminate: Callable[[str], Awaitable[list[str]]],
    ) -> None:
        """Attach control-owned resource protection to the execution-session lifecycle."""
        self._auto_cleanup_blocked = auto_cleanup_blocked
        self._before_terminate = before_terminate

    async def aclose(self) -> None:
        tasks = tuple(self._reconcile_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reconcile_tasks.clear()
        self._missing_by_executor.clear()
        self._activity_by_session.clear()
        self._locks.clear()

    async def executor_session_eligibility(
        self, executor_id: str
    ) -> tuple[bool, tuple[str, ...]]:
        """Explain whether one executor may admit a new execution session."""
        record = self._state.snapshot_executors().get(executor_id)
        if record is None:
            return (False, ("unknown",))
        reasons: list[str] = []
        if record.revoked_at is not None:
            reasons.append("revoked")
        if record.draining:
            reasons.append("draining")
        if not await self._transport.is_online(executor_id):
            reasons.append("offline")
        queued, offered, command_limit = await self._transport.command_status(
            executor_id
        )
        if queued + offered >= command_limit:
            reasons.append("command_capacity_full")
        hello = await self._transport.inventory(executor_id)
        if hello is None:
            reasons.append("inventory_unavailable")
        else:
            if hello.runtime.workgate_version != __version__:
                reasons.append("runtime_update_required")
            if EXECUTOR_CAPABILITY_SESSIONS not in hello.capabilities:
                reasons.append("sessions_unsupported")
        return (not reasons, tuple(reasons))

    def executor_active_session_count(self, executor_id: str) -> int:
        """Return creating or active execution sessions bound to one executor."""
        return sum(
            record.status in {"creating", "active"}
            and str(record.executor_id) == executor_id
            for record in self._state.snapshot_sessions().values()
        )

    def session_capacity(self) -> tuple[int, int | None, bool]:
        """Return current global non-ended session usage and admission capacity."""
        current = self._nonended_session_count()
        maximum = self._max_agent_sessions
        available = maximum is None or current < maximum
        return (current, maximum, available)

    async def set_executor_draining(
        self, executor_id: str, *, draining: bool
    ) -> ExecutorTrustRecord:
        """Linearize durable drain state with new-session admission."""
        async with self._capacity_lock:
            return self._state.set_executor_draining(
                executor_id, draining=draining
            )

    async def select_executor(self, executor_id: str | None = None) -> str:
        """Choose only one executor currently eligible for new sessions."""
        if executor_id is not None:
            eligible, reasons = await self.executor_session_eligibility(
                executor_id
            )
            if eligible:
                return executor_id
            detail = ", ".join(reasons) if reasons else "not eligible"
            raise RuntimeError(
                f"executor {executor_id!r} is not currently eligible for sessions: {detail}"
            )

        candidates: list[str] = []
        for record in self._state.snapshot_executors().values():
            candidate = str(record.executor_id)
            eligible, _reasons = await self.executor_session_eligibility(
                candidate
            )
            if eligible:
                candidates.append(candidate)
        if len(candidates) != 1:
            raise PublicToolRuntimeError(
                "session_start requires exactly one eligible executor or an explicit "
                "executor_id"
            )
        return candidates[0]

    async def start_session(
        self,
        *,
        workdir: str | None = None,
        label: str | None = None,
        executor_id: str | None = None,
        task_id: str | None = None,
        reserved_session_id: str | None = None,
    ) -> JsonValue:
        """Create once; a private caller may persist the native ID in advance."""
        if reserved_session_id is not None and (
            executor_id is None or task_id is None
        ):
            raise ValueError(
                "Reserved sessions require an explicit executor and task"
            )
        session_id = (
            TypeAdapter(SessionId).validate_python(reserved_session_id)
            if reserved_session_id is not None
            else new_session_id()
        )
        async with self._capacity_lock:
            if session_id in self._state.snapshot_sessions():
                raise ValueError("Session identity is already in use")
            await self._reap_for_capacity()
            self._require_capacity()
            selected = await self.select_executor(executor_id)
            now = self._clock()
            record = ControlSessionRecord(
                session_id=session_id,
                executor_id=selected,
                task_id=task_id,
                workdir=None,
                label=label,
                status="creating",
                created_at=now,
                updated_at=now,
            )
            if record.task_id is None:
                if self._implicit_task_creator is None:
                    raise ValueError("implicit task creation is unavailable")
                record = self._implicit_task_creator(record)
            elif self._task_session_admitter is None:
                raise ValueError("semantic task attachment is unavailable")
            else:
                self._task_session_admitter(record)
        lock = self._lock(session_id)
        async with lock:
            try:
                result = await self._transport.call(
                    selected,
                    SESSION_CREATE_OP,
                    {"workdir": workdir, "label": label},
                    session_id=session_id,
                )
            except (asyncio.CancelledError, TimeoutError) as exc:
                if not abandoned_command_was_offered(exc):
                    self._discard_failed_create(record)
                else:
                    await self._reconcile_ambiguous_create(record)
                raise
            except ExecutorTransportError as exc:
                if not abandoned_command_was_offered(exc):
                    self._discard_failed_create(record)
                else:
                    await self._reconcile_ambiguous_create(record)
                raise
            return self._finish_create(record, result)

    async def call_session_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
    ) -> JsonValue:
        session_id = self._required_session_id(args)
        lock = self._lock(session_id)
        async with lock:
            record = self._require_status(session_id, {"active"})
            await self._require_available(record)
            if tool_name in _BROWSER_TOOL_NAMES:
                hello = await self._transport.inventory(str(record.executor_id))
                if (
                    hello is None
                    or EXECUTOR_CAPABILITY_BROWSER not in hello.capabilities
                ):
                    raise BrowserUnavailableError(
                        "structured browser automation is unavailable on the bound executor"
                    )
            if tool_name in _GUI_TOOL_NAMES:
                hello = await self._transport.inventory(str(record.executor_id))
                if (
                    hello is None
                    or EXECUTOR_CAPABILITY_GUI not in hello.capabilities
                ):
                    raise GuiUnavailableError(
                        "native desktop GUI automation is unavailable on the bound executor"
                    )
            wire_args = {
                key: value for key, value in args.items() if key != "session_id"
            }
            result = await self._transport.call(
                str(record.executor_id),
                tool_name,
                wire_args,
                session_id=session_id,
            )
            if result.ok:
                self.observe_session_activity(session_id)
            else:
                await self.reconcile_session_activity_after_error(record)
            payload = self._unwrap(result)
            return payload

    async def change_workdir(self, session_id: str, workdir: str) -> JsonValue:
        lock = self._lock(session_id)
        async with lock:
            record = self._require_status(session_id, {"active"})
            await self._require_available(record)
            result = await self._transport.call(
                str(record.executor_id),
                SESSION_CHANGE_WORKDIR_OP,
                {"workdir": workdir},
                session_id=session_id,
            )
            if not result.ok:
                await self.reconcile_session_activity_after_error(record)
            payload = self._unwrap(result)
            resolved = self._executor_workdir(payload)
            now = self._clock()
            record = self._state.update_session(
                session_id,
                workdir=resolved,
                updated_at=now,
            )
            self.observe_session_activity(session_id, observed_at=now)
            return self._with_executor_binding(record, payload)

    async def end_session(
        self, session_id: str, *, force: bool = False
    ) -> dict[str, Any]:
        lock = self._lock(session_id)
        async with lock:
            record = self._require_status(
                session_id, {"creating", "active", "terminating"}
            )
            return await self._end_record_locked(record, force=force)

    async def end_reserved_session(
        self, session_id: str, *, executor_id: str
    ) -> bool:
        """Terminate the exact private reservation; absence must be confirmed."""
        async with self._lock(session_id):
            record = self._state.snapshot_sessions().get(session_id)
            if record is None:
                return False
            if record.executor_id != executor_id:
                raise PermissionError("Session reservation binding mismatch")
            if record.status == "ended":
                return record.executor_absence_confirmed
            result = await self._end_record_locked(record, force=False)
            return result["ended"] is True and not result["force_released"]

    async def _end_record_locked(
        self, record: ControlSessionRecord, *, force: bool
    ) -> dict[str, Any]:
        session_id = str(record.session_id)
        if record.status != "terminating":
            record = self._state.update_session(
                session_id, status="terminating", updated_at=self._clock()
            )
        control_stopped_jobs: list[str] = []
        if self._before_terminate is not None:
            control_stopped_jobs = await self._before_terminate(session_id)
        try:
            result = await self._transport.call(
                str(record.executor_id),
                SESSION_TERMINATE_OP,
                {},
                session_id=session_id,
            )
        except ExecutorTransportError:
            if not force:
                raise
            self._mark_ended(record)
            return {
                "session_id": session_id,
                "executor_id": str(record.executor_id),
                "ended": True,
                "force_released": True,
                "stopped_jobs": control_stopped_jobs,
            }
        payload = self._unwrap(result)
        if not isinstance(payload, dict) or payload.get("absent") is not True:
            raise RuntimeError("executor did not confirm session absence")
        self._mark_ended(record, confirmed=True)
        executor_stopped_jobs = payload.get("stopped_jobs", [])
        stopped_jobs = list(
            dict.fromkeys(
                [*control_stopped_jobs, *executor_stopped_jobs]
                if isinstance(executor_stopped_jobs, list)
                else control_stopped_jobs
            )
        )
        return {
            "session_id": session_id,
            "executor_id": str(record.executor_id),
            "ended": True,
            "force_released": False,
            "stopped_jobs": stopped_jobs,
            "stopped_shells": payload.get("stopped_shells", []),
            "stopped_browsers": payload.get("stopped_browsers", []),
        }

    async def retention_preview(
        self,
        *,
        limit: int = 16,
        offset: int = 0,
        executor_id: str | None = None,
    ) -> dict[str, Any]:
        """Inspect bounded retention candidates without ending any Session."""
        if not 1 <= limit <= _RETENTION_SWEEP_BATCH_SIZE or offset < 0:
            raise ValueError("invalid retention preview pagination")
        if (
            executor_id is not None
            and executor_id not in self._state.snapshot_executors()
        ):
            raise ValueError(f"unknown executor_id {executor_id!r}")
        retention = self._agent_session_retention_s
        cutoff = self._clock() - retention if retention else None
        records = tuple(
            r
            for r in self._state.snapshot_sessions().values()
            if executor_id is None or str(r.executor_id) == executor_id
        )
        status_counts = {
            status: sum(r.status == status for r in records)
            for status in ("creating", "active", "terminating", "ended")
        }
        candidates = (
            sorted(
                (
                    r
                    for r in records
                    if r.status == "active" and r.created_at < cutoff
                ),
                key=lambda r: (r.created_at, str(r.session_id)),
            )
            if cutoff is not None
            else []
        )
        semaphore = asyncio.Semaphore(4)

        async def inspect(record: ControlSessionRecord) -> dict[str, Any]:
            async with semaphore:
                assert cutoff is not None
                session_id = str(record.session_id)
                target = str(record.executor_id)
                reason = "unconfirmed"
                last_active_at: float | None = None
                try:
                    if not await self._transport.is_online(target):
                        reason = "executor_offline"
                    elif (
                        self._auto_cleanup_blocked is not None
                        and await self._auto_cleanup_blocked(session_id)
                    ):
                        reason = "control_job_active"
                    else:
                        summary = await self._lookup_session_summary(record)
                        if summary is None:
                            # A cached missing hint may be stale after reconnect.
                            reason = "unconfirmed"
                        else:
                            last_active_at = summary.last_active_at
                            if self._cleanup_eligible(summary, cutoff=cutoff):
                                reason = "eligible_at_check"
                            elif summary.has_persistent_shells:
                                reason = "persistent_shell_active"
                            elif summary.has_active_jobs:
                                reason = "executor_job_active"
                            elif summary.last_active_at is None:
                                reason = "activity_unknown"
                            elif summary.last_active_at >= cutoff:
                                reason = "recent_activity"
                except Exception:
                    logger.exception(
                        "Retention preview failed for %s", session_id
                    )
                    reason = "unconfirmed"
                return {
                    "session_id": session_id,
                    "executor_id": target,
                    "task_id": str(record.task_id) if record.task_id else None,
                    "created_at": record.created_at,
                    "last_active_at": last_active_at,
                    "reason": reason,
                    "eligible": reason == "eligible_at_check",
                }

        rows = await asyncio.gather(
            *(inspect(record) for record in candidates[offset : offset + limit])
        )
        next_offset = offset + len(rows)
        return {
            "retention_s": retention,
            "cutoff": cutoff,
            "executor_id": executor_id,
            "status_counts": status_counts,
            "too_new_count": status_counts["active"] - len(candidates)
            if cutoff is not None
            else 0,
            "age_candidate_count": len(candidates),
            "offset": offset,
            "rows": rows,
            "next_offset": next_offset
            if next_offset < len(candidates)
            else None,
        }

    async def cleanup_retained_session(
        self, session_id: str, *, expected_last_active_at: float
    ) -> dict[str, Any]:
        """End one previewed idle Session only if authoritative state still matches."""
        record = self._state.snapshot_sessions().get(session_id)
        if record is None:
            raise ValueError(f"unknown session_id {session_id!r}")
        reason = "ineligible_or_changed"
        if self._agent_session_retention_s == 0:
            reason = "retention_disabled"
        elif record.status != "active":
            reason = "not_active"
        else:
            cutoff = self._clock() - self._agent_session_retention_s
            if record.created_at >= cutoff:
                reason = "too_new"
            elif await self._auto_end_if_eligible(
                record,
                cutoff=cutoff,
                expected_last_active_at=expected_last_active_at,
            ):
                reason = "ended"
        return {
            "session_id": session_id,
            "executor_id": str(record.executor_id),
            "task_id": str(record.task_id) if record.task_id else None,
            "ended": reason == "ended",
            "reason": reason,
        }

    async def reap_expired_sessions(self) -> None:
        """Safely expire a bounded slice of idle sessions even without new admissions."""
        if self._agent_session_retention_s == 0:
            return
        # A creating session may still have an unconfirmed remote create.
        # Periodic cleanup only reaps active sessions after an authoritative
        # Executor activity/resource lookup; leave ambiguous creates alone.
        cutoff = self._clock() - self._agent_session_retention_s
        # A Session cannot have been idle since before its Control creation.
        # Recent Sessions must not consume the bounded hourly lookup budget.
        records = tuple(
            record
            for record in self._cleanup_records()
            if record.status == "active" and record.created_at < cutoff
        )
        if not records:
            return
        count = min(len(records), _RETENTION_SWEEP_BATCH_SIZE)
        start = self._retention_scan_offset % len(records)
        self._retention_scan_offset = (start + count) % len(records)
        for index in range(count):
            record = records[(start + index) % len(records)]
            try:
                # A cached missing observation may be stale after a reconnect.
                # Never terminate a recovered session based only on that hint.
                if (
                    str(record.session_id)
                    in self._missing_by_executor.get(
                        str(record.executor_id), {}
                    )
                    and await self._lookup_session_summary(record) is None
                ):
                    continue
                await self._auto_end_if_eligible(record, cutoff=cutoff)
            except Exception:
                logger.exception(
                    "Failed to reap expired session %s", record.session_id
                )

    async def _reap_for_capacity(self) -> None:
        maximum = self._max_agent_sessions
        if maximum is None:
            return
        now = self._clock()
        if self._agent_session_retention_s > 0:
            cutoff = now - self._agent_session_retention_s
            for record in self._cleanup_records():
                await self._auto_end_if_eligible(record, cutoff=cutoff)

        if self._nonended_session_count() < maximum:
            return
        overflow_cutoff = now - _ACTIVE_SESSION_WINDOW_S
        candidates: list[tuple[float, ControlSessionRecord]] = []
        for record in self._cleanup_records():
            observed_activity = await self._cleanup_activity_before_cutoff(
                record, cutoff=overflow_cutoff
            )
            if observed_activity is None:
                continue
            candidates.append((observed_activity, record))
        candidates.sort(key=lambda item: (item[0], item[1].created_at))
        for observed_activity, record in candidates:
            if self._nonended_session_count() < maximum:
                break
            await self._auto_end_if_eligible(
                record,
                cutoff=overflow_cutoff,
                expected_last_active_at=observed_activity,
            )

    async def _auto_end_if_eligible(
        self,
        record: ControlSessionRecord,
        *,
        cutoff: float,
        expected_last_active_at: float | None = None,
    ) -> bool:
        session_id = str(record.session_id)
        async with self._lock(session_id):
            current = self._state.snapshot_sessions().get(session_id)
            if (
                current is None
                or current.status not in {"creating", "active"}
                or current.executor_id != record.executor_id
            ):
                return False
            if (
                self._auto_cleanup_blocked is not None
                and await self._auto_cleanup_blocked(session_id)
            ):
                return False
            # An expected activity observation requires a fresh Executor check
            # when a cached missing hint might otherwise support expiration.
            if (
                expected_last_active_at is not None
                and current.status == "active"
                and session_id
                in self._missing_by_executor.get(str(current.executor_id), {})
                and await self._lookup_session_summary(current) is None
            ):
                return False
            observed_activity = await self._cleanup_activity_before_cutoff(
                current, cutoff=cutoff
            )
            if observed_activity is None:
                return False
            if (
                expected_last_active_at is not None
                and observed_activity != expected_last_active_at
            ):
                return False
            await self._end_record_locked(current, force=False)
            return True

    async def _cleanup_activity_before_cutoff(
        self, record: ControlSessionRecord, *, cutoff: float
    ) -> float | None:
        """Return authoritative cleanup age without guessing executor activity."""
        if record.status == "creating":
            return record.updated_at if record.updated_at < cutoff else None
        if record.status != "active":
            return None
        executor_id = str(record.executor_id)
        missing_since = self._missing_by_executor.get(executor_id, {}).get(
            str(record.session_id)
        )
        if missing_since is not None:
            if not await self._transport.is_online(executor_id):
                return None
            return missing_since if missing_since < cutoff else None
        summary = await self._lookup_session_summary(record)
        if not self._cleanup_eligible(summary, cutoff=cutoff):
            return None
        assert summary is not None and summary.last_active_at is not None
        return summary.last_active_at

    async def reconcile_session_activity_after_error(
        self, record: ControlSessionRecord
    ) -> None:
        """Repair activity/availability from a read-only executor lookup."""
        await self._lookup_session_summary(record)

    async def _lookup_session_summary(
        self, record: ControlSessionRecord
    ) -> SessionInventorySummary | None:
        executor_id = str(record.executor_id)
        session_id = str(record.session_id)
        if not await self._transport.is_online(executor_id):
            return None
        try:
            result = await self._transport.call(
                executor_id,
                SESSION_LOOKUP_OP,
                {},
                session_id=session_id,
                timeout_s=_LOOKUP_TIMEOUT_S,
            )
        except Exception:
            return None
        if not result.ok:
            return None
        if result.result is None:
            missing = self._missing_by_executor.setdefault(executor_id, {})
            missing.setdefault(session_id, float(self._clock()))
            self._replace_session_activity(session_id, None)
            return None
        try:
            summary = SessionInventorySummary.model_validate(result.result)
        except Exception:
            return None
        if str(summary.session_id) != session_id:
            logger.warning(
                "Executor returned mismatched session lookup for %s", session_id
            )
            return None
        missing = self._missing_by_executor.get(executor_id)
        if missing is not None:
            missing.pop(session_id, None)
            if not missing:
                self._missing_by_executor.pop(executor_id, None)
        self._replace_session_activity(session_id, summary.last_active_at)
        return summary

    @staticmethod
    def _cleanup_eligible(
        summary: SessionInventorySummary | None, *, cutoff: float
    ) -> bool:
        return bool(
            summary is not None
            and summary.last_active_at is not None
            and summary.last_active_at < cutoff
            and not summary.has_persistent_shells
            and not summary.has_active_jobs
        )

    def _cleanup_records(self) -> tuple[ControlSessionRecord, ...]:
        return tuple(
            record
            for record in self._state.snapshot_sessions().values()
            if record.status in {"creating", "active"}
        )

    def _nonended_session_count(self) -> int:
        return sum(
            record.status != "ended"
            for record in self._state.snapshot_sessions().values()
        )

    def _require_capacity(self) -> None:
        maximum = self._max_agent_sessions
        if maximum is not None and self._nonended_session_count() >= maximum:
            raise RuntimeError(
                "execution session limit reached: "
                f"{self._nonended_session_count()}/{maximum} (Control max_agent_sessions); "
                "end an idle session or configure max_agent_sessions: null"
            )

    async def reconcile_hello(self, executor_id: str) -> None:
        """Reconcile only against one complete authenticated executor inventory."""
        hello = await self._transport.inventory(executor_id)
        if (
            hello is None
            or EXECUTOR_CAPABILITY_SESSIONS not in hello.capabilities
        ):
            return
        reported = {str(item.session_id): item for item in hello.sessions}
        all_records = self._state.snapshot_sessions()
        observed_at = float(self._clock())
        previous_missing = self._missing_by_executor.get(executor_id, {})
        bound = {
            session_id: record
            for session_id, record in all_records.items()
            if str(record.executor_id) == executor_id
            and record.status != "ended"
        }
        missing_on_executor: dict[str, float] = {}
        for session_id, record in bound.items():
            item = reported.get(session_id)
            if record.status == "terminating":
                if item is None:
                    self._mark_ended(record, confirmed=True)
                else:
                    self._schedule_termination(record)
                continue
            if item is not None:
                self._merge_session_activity_from_hello(
                    session_id, item.last_active_at
                )
                if record.status == "creating" or (
                    record.workdir != item.workdir
                ):
                    self._state.update_session(
                        session_id,
                        status="active",
                        workdir=item.workdir,
                        updated_at=self._clock(),
                    )
                continue
            if (
                record.status == "creating"
                and record.updated_at <= observed_at - _ACTIVE_SESSION_WINDOW_S
            ):
                # A complete authenticated Hello is an Executor-side barrier
                # for earlier offered session.create mutations. Confirm absence
                # again via termination; never discard a possibly live create.
                self._schedule_termination(record, only_if_creating=True)
            if record.status == "active":
                previous_observation = previous_missing.get(session_id)
                missing_on_executor[session_id] = (
                    observed_at
                    if previous_observation is None
                    else previous_observation
                )
        if missing_on_executor:
            self._missing_by_executor[executor_id] = missing_on_executor
        else:
            self._missing_by_executor.pop(executor_id, None)

        for session_id in reported:
            record = all_records.get(session_id)
            if record is None:
                logger.warning(
                    "executor %s reported orphan session %s unknown to control",
                    executor_id,
                    session_id,
                )
            elif str(record.executor_id) != executor_id:
                logger.warning(
                    "executor %s reported session %s bound to executor %s",
                    executor_id,
                    session_id,
                    record.executor_id,
                )

    @asynccontextmanager
    async def session_admission(
        self,
        session_ids: tuple[str, ...],
        *,
        require_available: tuple[str, ...] | None = None,
    ):
        """Hold lifecycle locks and require selected active sessions to be available."""
        unique = tuple(dict.fromkeys(session_ids))
        availability = (
            set(unique) if require_available is None else set(require_available)
        )
        if not availability.issubset(set(unique)):
            raise ValueError(
                "availability admission must reference admitted sessions"
            )
        async with AsyncExitStack() as stack:
            for session_id in sorted(unique):
                await stack.enter_async_context(self._lock(session_id))
            records = tuple(
                self._require_status(session_id, {"active"})
                for session_id in unique
            )
            for record in records:
                if str(record.session_id) in availability:
                    await self._require_available(record)
            yield records

    async def admit_sessions(
        self, session_ids: tuple[str, ...]
    ) -> tuple[ControlSessionRecord, ...]:
        """Validate multi-session active admission without retaining the lease."""
        async with self.session_admission(session_ids) as records:
            return records

    def require_session_status(
        self, session_id: str, allowed: set[str]
    ) -> ControlSessionRecord:
        """Resolve one durable public session record for control-owned operations."""
        return self._require_status(session_id, allowed)

    async def session_availability(
        self, session_id: str
    ) -> SessionAvailability:
        """Project executor availability without mutating durable session lifecycle."""
        record = self._state.snapshot_sessions().get(session_id)
        if record is None:
            raise ValueError(
                f"unknown session_id {session_id!r}; call session_start first"
            )
        if record.status != "active":
            return record.status
        executor_id = str(record.executor_id)
        if not await self._transport.is_online(executor_id):
            return "executor_offline"
        if session_id in self._missing_by_executor.get(executor_id, {}):
            return "missing_on_executor"
        return "available"

    async def session_activity_projection(
        self, session_id: str
    ) -> tuple[SessionAvailability, float | None]:
        """Project availability plus process-local activity without executor RPC."""
        record = self._state.snapshot_sessions().get(session_id)
        if record is None:
            raise ValueError(
                f"unknown session_id {session_id!r}; call session_start first"
            )
        availability = await self.session_availability(session_id)
        return availability, self._activity_by_session.get(session_id)

    def observe_session_activity(
        self, session_id: str, *, observed_at: float | None = None
    ) -> None:
        """Refresh one process-local activity observation without durable writes."""
        value = float(self._clock() if observed_at is None else observed_at)
        previous = self._activity_by_session.get(session_id)
        if previous is None or value > previous:
            self._activity_by_session[session_id] = value

    def _merge_session_activity_from_hello(
        self, session_id: str, observed_at: float | None
    ) -> None:
        """Advance activity from an unordered reconnect snapshot without rollback."""
        if observed_at is None:
            return
        self.observe_session_activity(session_id, observed_at=observed_at)

    def _replace_session_activity(
        self, session_id: str, observed_at: float | None
    ) -> None:
        """Apply one authoritative ordered executor activity observation exactly."""
        if observed_at is None:
            self._activity_by_session.pop(session_id, None)
            return
        self._activity_by_session[session_id] = float(observed_at)

    def _discard_failed_create(self, record: ControlSessionRecord) -> None:
        if not record.task_created and self._task_session_discarder is not None:
            self._task_session_discarder(record)
            return
        self._state.remove_session(str(record.session_id))
        if record.task_created and self._implicit_task_discarder is not None:
            self._implicit_task_discarder(str(record.task_id))

    def _finish_create(
        self, record: ControlSessionRecord, result: ExecutorResult
    ) -> JsonValue:
        if not result.ok:
            assert result.error is not None
            if result.error.code != _CREATE_UNCONFIRMED:
                self._discard_failed_create(record)
            raise RuntimeError(
                f"executor session.create failed: {result.error.code}: {result.error.message}"
            )
        payload = self._unwrap(result)
        resolved = self._executor_workdir(payload)
        now = self._clock()
        record = self._state.update_session(
            str(record.session_id),
            status="active",
            workdir=resolved,
            updated_at=now,
        )
        self.observe_session_activity(str(record.session_id), observed_at=now)
        response = self._with_executor_binding(record, payload)
        response["task_created"] = record.task_created
        if record.task_created:
            notice = f"Created Task {record.task_id} automatically and attached this Session."
            response["message"] = (
                f"{notice} {response.get('message', '')}".strip()
            )
        return response

    async def _reconcile_ambiguous_create(
        self, record: ControlSessionRecord
    ) -> None:
        executor_id = str(record.executor_id)
        if not await self._transport.is_online(executor_id):
            return
        try:
            result = await self._transport.call(
                executor_id,
                SESSION_LOOKUP_OP,
                {},
                session_id=str(record.session_id),
                timeout_s=_LOOKUP_TIMEOUT_S,
            )
        except Exception:
            return
        if not result.ok or result.result is None:
            return
        try:
            item = SessionInventorySummary.model_validate(result.result)
        except Exception:
            return
        current = self._state.snapshot_sessions().get(str(record.session_id))
        if (
            item.session_id != record.session_id
            or current is None
            or current.status != "creating"
            or current.executor_id != record.executor_id
            or current.task_id != record.task_id
        ):
            return
        self._state.update_session(
            str(record.session_id),
            status="active",
            workdir=item.workdir,
            updated_at=self._clock(),
        )
        self._replace_session_activity(
            str(record.session_id), item.last_active_at
        )

    async def lookup_reserved_session(
        self, session_id: str, *, executor_id: str, task_id: str
    ) -> ControlSessionRecord | None:
        """Read-only native creation evidence, never re-offer a create.

        The private caller must authorize its durable reservation first. None
        means there is no confirmed active record, not permission to retry.
        """
        async with self._lock(session_id):
            record = self._state.snapshot_sessions().get(session_id)
            if record is None:
                return None
            if record.executor_id != executor_id or record.task_id != task_id:
                raise PermissionError("Session reservation binding mismatch")
            if record.status == "creating":
                await self._reconcile_ambiguous_create(record)
                record = self._state.snapshot_sessions().get(session_id)
            return (
                record
                if record is not None and record.status == "active"
                else None
            )

    def _schedule_termination(
        self, record: ControlSessionRecord, *, only_if_creating: bool = False
    ) -> None:
        task = asyncio.create_task(
            self._continue_termination(
                record, only_if_creating=only_if_creating
            ),
            name=f"workgate-session-reconcile-{record.session_id}",
        )
        self._reconcile_tasks.add(task)
        task.add_done_callback(self._reconcile_tasks.discard)

    async def _continue_termination(
        self, record: ControlSessionRecord, *, only_if_creating: bool
    ) -> None:
        await asyncio.sleep(0)
        try:
            session_id = str(record.session_id)
            async with self._lock(session_id):
                current = self._state.snapshot_sessions().get(session_id)
                if current is None or current.status == "ended":
                    return
                # The original create may have completed after the Hello
                # snapshot. Never terminate a newly active Session because of
                # an earlier observation of absence.
                if only_if_creating and current.status != "creating":
                    return
                await self._end_record_locked(current, force=False)
        except Exception:
            return

    def _mark_ended(
        self, record: ControlSessionRecord, *, confirmed: bool = False
    ) -> None:
        self._activity_by_session.pop(str(record.session_id), None)
        missing = self._missing_by_executor.get(str(record.executor_id))
        if missing is not None:
            missing.pop(str(record.session_id), None)
            if not missing:
                self._missing_by_executor.pop(str(record.executor_id), None)
        self._state.update_session(
            str(record.session_id),
            status="ended",
            executor_absence_confirmed=confirmed,
            updated_at=self._clock(),
        )

    async def _require_available(self, record: ControlSessionRecord) -> None:
        availability = await self.session_availability(str(record.session_id))
        if availability == "available":
            return
        if availability == "executor_offline":
            raise PublicToolRuntimeError(
                f"session {record.session_id!r} executor is offline"
            )
        if availability == "missing_on_executor":
            raise PublicToolRuntimeError(
                f"session {record.session_id!r} is missing on executor"
            )
        raise PublicToolRuntimeError(
            f"session {record.session_id!r} is {availability}; executor work is unavailable"
        )

    def _require_status(
        self, session_id: str, allowed: set[str]
    ) -> ControlSessionRecord:
        record = self._state.snapshot_sessions().get(session_id)
        if record is None:
            raise ValueError(
                f"unknown session_id {session_id!r}; call session_start first"
            )
        if record.status not in allowed:
            raise ValueError(
                f"session {session_id!r} is {record.status}; operation requires {sorted(allowed)}"
            )
        return record

    def _lock(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    @staticmethod
    def _required_session_id(args: dict[str, Any]) -> str:
        value = args.get("session_id")
        if not isinstance(value, str) or not value:
            raise ValueError("machine-facing tool requires session_id")
        return value

    @staticmethod
    def _unwrap(result: ExecutorResult) -> JsonValue:
        if not result.ok:
            assert result.error is not None
            if result.error.data is not None:
                raise exception_from_tool_error(dict(result.error.data))
            raise RuntimeError(
                f"executor operation failed: {result.error.code}: {result.error.message}"
            )
        return result.result

    @staticmethod
    def _executor_workdir(payload: JsonValue) -> str:
        if not isinstance(payload, dict):
            raise RuntimeError("executor session result is not an object")
        value = payload.get("workdir")
        if not isinstance(value, str) or not value:
            raise RuntimeError("executor session result is missing workdir")
        return value

    @staticmethod
    def _with_executor_binding(
        record: ControlSessionRecord, payload: JsonValue
    ) -> dict[str, JsonValue]:
        if not isinstance(payload, dict):
            raise RuntimeError("executor session result is not an object")
        result = {**payload, "executor_id": str(record.executor_id)}
        if record.task_id is not None:
            result["task_id"] = str(record.task_id)
        return result
