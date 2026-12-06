"""Shell-backed tracked-job lifecycle operations."""

import contextlib
from collections.abc import Mapping
from typing import Any

from pydantic import TypeAdapter

from workgate_core.audit import audit
from workgate_core.config.executor import ExecutorConfig
from workgate_core.jobs import status as job_status
from workgate_core.jobs.persistence import (
    TERMINAL_STATUSES,
)
from workgate_core.jobs.persistence import (
    prune_store as _prune_store,
)
from workgate_core.jobs.persistence import (
    remove_attempt_files as _remove_attempt_files,
)
from workgate_core.jobs.persistence import (
    remove_attempt_paths as _remove_attempt_paths,
)
from workgate_core.jobs.projection import compact_job
from workgate_core.jobs.recovery import store_transaction as _store_transaction
from workgate_core.jobs.state import (
    ACTIVE_STATUSES,
    JobAttemptPaths,
    JobIdentityInUseError,
    JobRow,
    JobStatusPayload,
    MutableJobRow,
    job_attempt_state,
)
from workgate_core.jobs.state import (
    begin_job_operation as _begin_job_operation,
)
from workgate_core.jobs.state import (
    clear_job_operation as _clear_job_operation,
)
from workgate_core.jobs.state import (
    discard_job_operation as _discard_job_operation,
)
from workgate_core.jobs.state import (
    find_session_job as _find_session_job,
)
from workgate_core.jobs.state import (
    job_operation_matches as _job_operation_matches,
)
from workgate_core.jobs.state import (
    job_shell_id as _job_shell_id,
)
from workgate_core.jobs.state import (
    new_job_id as _new_job_id,
)
from workgate_core.jobs.state import (
    public_job as _public_job,
)
from workgate_core.jobs.state import (
    utc as _utc,
)
from workgate_protocol.errors import public_error_type
from workgate_protocol.protocol.executor import (
    JobInventorySummary,
    ReservedJobAttemptRequest,
)
from workgate_protocol.protocol.ids import ReservedJobId
from workgate_protocol.schemas.result_models.jobs import (
    JobListOutput,
    JobRetryOutput,
    JobStartOutput,
    JobStopOutput,
    JobTailOutput,
    ReservedJobAttemptReceipt,
)

from ..shell.shell import (
    authoritative_persistent_shell_ids_execute,
    kill_persistent_shell_execute,
    read_persistent_shell_output_execute,
    start_persistent_shell_execute,
)
from ..tool_session.lifecycle import session_lifecycle_lock
from ..tool_session.store import ToolSessionStore
from . import lifecycle as job_lifecycle

_shell_safe_name = job_lifecycle._shell_safe_name
_prepare_attempt = job_lifecycle._prepare_attempt
_clear_pending_retry = job_lifecycle._clear_pending_retry
_adopt_pending_retry = job_lifecycle._adopt_pending_retry


def _managed_job_has_local_task(_job: Mapping[str, Any]) -> bool:
    """Reject accidental managed-row reconciliation in the shell backend."""
    return False


def _managed_job_liveness(_job: Mapping[str, Any]) -> str:
    """Return a terminal fallback that is unreachable for shell-only callers."""
    return "dead"


def _read_status(job: Mapping[str, Any]) -> JobStatusPayload | None:
    """Read one shell attempt status through a patchable backend seam."""
    return job_lifecycle._read_status(job)


def _read_status_path(raw_path: Any) -> JobStatusPayload | None:
    """Read one explicit shell status path through a patchable backend seam."""
    return job_lifecycle._read_status_path(raw_path)


def _refresh_job_status(
    job: MutableJobRow,
    active_shells: set[str] | None,
    now: float | None = None,
) -> MutableJobRow:
    """Reconcile one shell row without importing the managed backend."""
    if str(job.get("kind") or "shell") == "managed":
        raise RuntimeError("managed job passed to shell job lifecycle")
    return job_lifecycle._refresh_job_status(
        job,
        active_shells,
        now,
        managed_job_has_local_task=_managed_job_has_local_task,
        managed_job_liveness=_managed_job_liveness,
        read_status=_read_status,
        read_status_path=_read_status_path,
    )


async def list_shell_jobs_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    include_finished: bool = True,
) -> JobListOutput:
    """List shell-backed jobs while the owner session lifecycle lock is held."""
    session_store.touch_session(session_id)
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    now = _utc()
    with _store_transaction() as store:
        jobs = store.get("jobs", [])
        if not isinstance(jobs, list):
            jobs = []
            store["jobs"] = jobs
        owned: list[MutableJobRow] = []
        for row in jobs:
            if not isinstance(row, dict):
                continue
            if str(row.get("kind") or "shell") == "managed":
                continue
            if str(row.get("session_id") or "") != session_id:
                continue
            _refresh_job_status(row, active, now)
            owned.append(row)
        _prune_store(store, max_jobs=config.max_jobs)
        rows = [
            _public_job(row)
            for row in owned
            if include_finished or row.get("status") not in TERMINAL_STATUSES
        ]
        counts: dict[str, int] = {}
        for row in owned:
            status = str(row.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
    rows.sort(key=lambda item: item.created_at, reverse=True)
    return JobListOutput(jobs=rows, counts=counts)


async def tail_shell_job_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    job_id: str,
    lines: int = 200,
) -> JobTailOutput:
    """Read one shell-backed job while the owner session lifecycle lock is held."""
    session_store.touch_session(session_id)
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    with _store_transaction() as store:
        job = _find_session_job(store, session_id, job_id)
        if str(job.get("kind") or "shell") == "managed":
            raise RuntimeError(f"job is not shell-backed: {job_id}")
        job = _refresh_job_status(job, active)
        public = _public_job(job)
        log_path = str(job.get("log_path") or "")
        shell_id = _job_shell_id(job)
        status = str(job.get("status") or "unknown")

    output = job_status._read_log_tail(
        log_path,
        lines,
        max_bytes=max(1, config.max_job_log_bytes),
    )
    if not output and status in ACTIVE_STATUSES and shell_id:
        try:
            tail = await read_persistent_shell_output_execute(
                config, shell_id, lines
            )
            output = str(tail.model_dump().get("output", ""))
        except Exception as exc:
            # The shell can exit while its durable receipt/log becomes visible.
            # Reconcile fresh evidence instead of classifying from stale inventory.
            active = await authoritative_persistent_shell_ids_execute(
                config, session_store
            )
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if _job_shell_id(current) == shell_id:
                    current = _refresh_job_status(current, active)
                    if (
                        current.get("status") == "running"
                        and active is not None
                        and shell_id in active
                    ):
                        current.update(
                            {
                                "updated_at": _utc(),
                                "error": f"persistent shell output capture failed: {exc}",
                            }
                        )
                public = _public_job(current)
                log_path = str(current.get("log_path") or "")
            output = job_status._read_log_tail(
                log_path, lines, max_bytes=max(1, config.max_job_log_bytes)
            )

    message = None
    if public.status in TERMINAL_STATUSES:
        message = (
            f"job completed with exit code {public.exit_code}"
            if public.exit_code is not None
            else f"job is {public.status}"
        )
    return JobTailOutput(job=public, output=output, message=message)


async def start_shell_job_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    command: str,
    cwd: str = ".",
    name: str | None = None,
    *,
    script_path: str | None = None,
    reserved_job_id: str | None = None,
) -> JobStartOutput:
    """Start one durable shell-backed job while its session lock is held."""
    session = session_store.touch_session(session_id)
    resolved_cwd = session_store.resolve_session_path(
        session, cwd, must_exist=True
    )
    job_id = (
        TypeAdapter(ReservedJobId).validate_python(reserved_job_id, strict=True)
        if reserved_job_id is not None
        else _new_job_id()
    )
    display_name = name or job_id
    shell_name = _shell_safe_name(f"{job_id}-{display_name}")
    active_shells = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    paths = None
    operation_id = None
    try:
        with _store_transaction() as store:
            if any(
                isinstance(row, dict) and row.get("job_id") == job_id
                for row in store.get("jobs", [])
            ):
                raise JobIdentityInUseError("Job identity is already in use")
            paths, runner_command = _prepare_attempt(
                config, job_id, 1, command, resolved_cwd
            )
            now = _utc()
            job: JobRow = {
                "job_id": job_id,
                "kind": "shell",
                "name": display_name,
                "status": "starting",
                "command": command,
                "cwd": str(resolved_cwd),
                "session_id": session_id,
                "shell_id": shell_name,
                "backend": None,
                "command_path": str(paths["command"]),
                "log_path": str(paths["log"]),
                "status_path": str(paths["status"]),
                "created_at": now,
                "updated_at": now,
                "last_started_at": None,
                "completed_at": None,
                "exit_code": None,
                "error": None,
                "log_truncated": False,
                "output_bytes": 0,
                "attempts": 1,
            }
            if script_path is not None:
                job["script_path"] = script_path
            operation_id = _begin_job_operation(job, "start")
            retained = []
            for row in store.get("jobs", []):
                if not isinstance(row, dict):
                    continue
                if (
                    str(row.get("session_id") or "") == session_id
                    and str(row.get("kind") or "shell") != "managed"
                ):
                    _refresh_job_status(row, active_shells, now)
                retained.append(row)
            store["jobs"] = retained
            _prune_store(store, max_jobs=config.max_jobs)
            store["jobs"].append(job)
    except BaseException:
        if operation_id is not None:
            _discard_job_operation(operation_id)
        _remove_attempt_paths(paths)
        raise

    assert paths is not None and operation_id is not None

    try:
        try:
            shell = await start_persistent_shell_execute(
                config,
                session_store,
                str(resolved_cwd),
                shell_name,
                runner_command,
                owner_session_id=session_id,
            )
        except Exception as exc:
            _remove_attempt_paths(paths)
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if current.get(
                    "status"
                ) == "starting" and _job_operation_matches(
                    current, operation_id
                ):
                    _clear_job_operation(current)
                    completed = _utc()
                    current.update(
                        {
                            "status": "failed",
                            "updated_at": completed,
                            "completed_at": completed,
                            "error": f"start failed: {public_error_type(exc)}: {exc}",
                        }
                    )
            raise

        shell_data = shell.model_dump()
        changed_while_starting = False
        try:
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if current.get(
                    "status"
                ) != "starting" or not _job_operation_matches(
                    current, operation_id
                ):
                    changed_while_starting = True
                else:
                    started_at = _utc()
                    _clear_job_operation(current)
                    current.update(
                        {
                            "status": "running",
                            "shell_id": shell_data["shell_id"],
                            "backend": shell_data.get("backend"),
                            "updated_at": started_at,
                            "last_started_at": started_at,
                            "error": None,
                        }
                    )
                public = _public_job(current)
        except Exception:
            with contextlib.suppress(Exception):
                await kill_persistent_shell_execute(
                    config, session_store, shell_data["shell_id"]
                )
            _remove_attempt_paths(paths)
            raise
        if changed_while_starting:
            with contextlib.suppress(Exception):
                await kill_persistent_shell_execute(
                    config, session_store, shell_data["shell_id"]
                )
            _remove_attempt_paths(paths)
            raise RuntimeError(f"job changed while starting: {job_id}")
        audit(
            "job_start",
            job_id=job_id,
            session=session_id,
            shell_id=shell_data["shell_id"],
            cwd=str(resolved_cwd),
            command=command,
        )
        return JobStartOutput(**public.model_dump())
    finally:
        _discard_job_operation(operation_id)


async def reconcile_shell_jobs_execute(
    config: ExecutorConfig, session_store: ToolSessionStore
) -> bool:
    """Reconcile durable shell-job state and authoritative shell membership."""
    with _store_transaction() as store:
        jobs = store.get("jobs", [])
        if not isinstance(jobs, list):
            return True
        owner_session_ids = sorted(
            {
                str(row.get("session_id") or "")
                for row in jobs
                if isinstance(row, dict)
                and str(row.get("kind") or "shell") != "managed"
                and row.get("session_id")
            }
        )

    inventory_authoritative = True
    for session_id in owner_session_ids:
        async with session_lifecycle_lock(session_id):
            active_shells = await authoritative_persistent_shell_ids_execute(
                config, session_store
            )
            if active_shells is None:
                inventory_authoritative = False
            now = _utc()
            with _store_transaction() as store:
                jobs = store.get("jobs", [])
                if not isinstance(jobs, list):
                    continue
                for row in jobs:
                    if not isinstance(row, dict):
                        continue
                    if str(row.get("kind") or "shell") == "managed":
                        continue
                    if str(row.get("session_id") or "") != session_id:
                        continue
                    _refresh_job_status(row, active_shells, now)

    active_shells = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    if active_shells is None:
        inventory_authoritative = False
    now = _utc()
    with _store_transaction() as store:
        jobs = store.get("jobs", [])
        if isinstance(jobs, list):
            for row in jobs:
                if not isinstance(row, dict):
                    continue
                if str(row.get("kind") or "shell") == "managed":
                    continue
                if row.get("session_id"):
                    continue
                _refresh_job_status(row, active_shells, now)
        _prune_store(store, max_jobs=config.max_jobs)
    return inventory_authoritative


def _job_reserved_shell_ids(row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            shell_id
            for shell_id in (
                _job_shell_id(row),
                str(row.get("pending_shell_id") or ""),
            )
            if shell_id
        )
    )


def shell_job_inventory_snapshot(
    session_ids: frozenset[str],
) -> tuple[tuple[JobInventorySummary, ...], frozenset[str]]:
    """Project retained executor jobs and their private backing-shell ids."""
    rows: list[JobInventorySummary] = []
    backing_shell_ids: set[str] = set()
    with _store_transaction() as store:
        jobs = store.get("jobs", [])
        if not isinstance(jobs, list):
            raise RuntimeError("tracked job store jobs field is invalid")
        for row in jobs:
            if not isinstance(row, dict):
                continue
            if str(row.get("kind") or "shell") == "managed":
                continue
            session_id = str(row.get("session_id") or "")
            if session_id not in session_ids:
                continue
            job_id = str(row.get("job_id") or "").strip()
            status = str(row.get("status") or "").strip()
            if not job_id or not status:
                raise RuntimeError(
                    "tracked executor job is missing durable inventory identity"
                )
            completed = row.get("completed_at")
            job = JobInventorySummary(
                job_id=job_id, session_id=session_id, status=status
            )
            # Preserve the actual lost status. Only a confirmed-absent
            # completed shell attempt is safe for native source cutover.
            job._shell_absence_confirmed = (
                status == "lost"
                and row.get("shell_absence_confirmed") is True
                and isinstance(completed, (int, float))
                and not isinstance(completed, bool)
                and completed > 0
                and not row.get("operation_id")
                and not row.get("pending_shell_id")
            )
            rows.append(job)
            backing_shell_ids.update(_job_reserved_shell_ids(row))
    rows.sort(key=lambda row: (str(row.session_id), row.job_id))
    return tuple(rows), frozenset(backing_shell_ids)


def shell_job_reserved_shell_ids() -> frozenset[str]:
    """Return backing-shell ids reserved by retained executor shell-job rows."""
    reserved: set[str] = set()
    with _store_transaction() as store:
        jobs = store.get("jobs", [])
        if not isinstance(jobs, list):
            raise RuntimeError("tracked job store jobs field is invalid")
        for row in jobs:
            if not isinstance(row, dict):
                continue
            if str(row.get("kind") or "shell") == "managed":
                continue
            reserved.update(_job_reserved_shell_ids(row))
    return frozenset(reserved)


async def stop_shell_job_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    job_id: str,
) -> JobStopOutput:
    """Stop one shell-backed job while its owner session lock is held."""
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    operation_id = ""
    shell_id = ""
    try:
        with _store_transaction() as store:
            job = _find_session_job(store, session_id, job_id)
            if str(job.get("kind") or "shell") == "managed":
                raise RuntimeError(f"job is not shell-backed: {job_id}")
            job = _refresh_job_status(job, active)
            shell_id = _job_shell_id(job)
            if job.get("status") == "lost":
                if active is None:
                    return JobStopOutput(
                        job=_public_job(job), killed=False, stderr=""
                    )
                if shell_id not in active:
                    completed = _utc()
                    job.update(
                        {
                            "status": "stopped",
                            "updated_at": completed,
                            "completed_at": completed,
                            "exit_code": None,
                            "error": None,
                        }
                    )
                    return JobStopOutput(
                        job=_public_job(job), killed=False, stderr=""
                    )
                job.update(
                    {
                        "status": "running",
                        "updated_at": _utc(),
                        "completed_at": None,
                    }
                )
            if job.get("status") != "running":
                return JobStopOutput(
                    job=_public_job(job), killed=False, stderr=""
                )
            job["status"] = "stopping"
            job["updated_at"] = _utc()
            operation_id = _begin_job_operation(job, "stop")
    except BaseException:
        _discard_job_operation(operation_id)
        raise

    try:
        try:
            result = await kill_persistent_shell_execute(
                config, session_store, shell_id
            )
        except Exception as exc:
            still_active = True
            active_after_failure = (
                await authoritative_persistent_shell_ids_execute(
                    config, session_store
                )
            )
            if active_after_failure is not None:
                still_active = shell_id in active_after_failure
            with _store_transaction() as store:
                job = _find_session_job(store, session_id, job_id)
                if (
                    job.get("status") == "stopping"
                    and _job_shell_id(job) == shell_id
                    and _job_operation_matches(job, operation_id)
                ):
                    completed = _utc()
                    job["status"] = "running" if still_active else "stopped"
                    job["updated_at"] = completed
                    job["error"] = (
                        f"stop failed: {public_error_type(exc)}: {exc}"
                    )
                    if not still_active:
                        job["completed_at"] = completed
                    else:
                        job["completed_at"] = None
                    _clear_job_operation(job)
            raise

        data = result.model_dump()
        killed = bool(data.get("killed"))
        stderr = str(data.get("stderr") or "")
        active_after_stop: set[str] | None = None
        if not killed:
            active_after_stop = (
                await authoritative_persistent_shell_ids_execute(
                    config, session_store
                )
            )
        with _store_transaction() as store:
            job = _find_session_job(store, session_id, job_id)
            if (
                job.get("status") == "stopping"
                and _job_shell_id(job) == shell_id
                and _job_operation_matches(job, operation_id)
            ):
                completed = _utc()
                if killed:
                    status = "stopped"
                elif active_after_stop is None or shell_id in active_after_stop:
                    status = "running"
                else:
                    status = "stopped"
                job.update(
                    {
                        "status": status,
                        "updated_at": completed,
                        "completed_at": completed
                        if status == "stopped"
                        else None,
                        "exit_code": None,
                        "error": None
                        if status == "stopped"
                        else stderr or "shell was not stopped",
                    }
                )
                _clear_job_operation(job)
            public = _public_job(job)
        audit(
            "job_stop",
            job_id=job_id,
            session=session_id,
            shell_id=shell_id,
            killed=killed,
        )
        return JobStopOutput(job=public, killed=killed, stderr=stderr)
    finally:
        _discard_job_operation(operation_id)


class ReservedJobRetryRejected(RuntimeError):
    """Private retry admission was refused before publishing a new attempt."""


async def retry_shell_job_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    job_id: str,
    *,
    reservation: ReservedJobAttemptRequest | None = None,
) -> JobRetryOutput:
    """Retry one terminal shell-backed job while lifecycle locks are held."""
    session = session_store.touch_session(session_id)
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    operation_id = ""
    admission_error = (
        ReservedJobRetryRejected if reservation is not None else RuntimeError
    )
    try:
        with _store_transaction() as store:
            job = _find_session_job(store, session_id, job_id)
            if str(job.get("kind") or "shell") == "managed":
                raise admission_error(f"job is not shell-backed: {job_id}")
            job = _refresh_job_status(job, active)
            if job.get("status") in ACTIVE_STATUSES:
                raise admission_error(f"job is still active: {job_id}")
            if reservation is not None and (
                reservation.job_id != job_id
                or reservation.retry_key is None
                or reservation.attempt != int(job.get("attempts") or 1) + 1
            ):
                raise ReservedJobRetryRejected(
                    "Native Job attempt changed before retry"
                )
            previous_shell_id = _job_shell_id(job)
            if previous_shell_id:
                if active is None:
                    raise admission_error(
                        "cannot retry job while previous attempt shell liveness "
                        f"is unknown: {job_id}"
                    )
                if previous_shell_id in active:
                    raise admission_error(
                        "cannot retry job while previous attempt shell is still "
                        f"active: {job_id}"
                    )
            attempts = int(job.get("attempts") or 1) + 1
            command = str(job.get("command") or "")
            resolved_cwd = session_store.resolve_session_path(
                session, str(job.get("cwd") or "."), must_exist=True
            )
            display_name = str(job.get("name") or job_id)
            shell_name = _shell_safe_name(f"{job_id}-{attempts}-{display_name}")
            job.update(
                {
                    "status": "retrying",
                    "updated_at": _utc(),
                    "pending_attempt": attempts,
                    "pending_shell_id": shell_name,
                }
            )
            if reservation is None:
                job.pop("retry_key", None)
            else:
                assert reservation.retry_key is not None
                job["retry_key"] = reservation.retry_key
            operation_id = _begin_job_operation(job, "retry")
    except BaseException:
        _discard_job_operation(operation_id)
        raise

    paths: JobAttemptPaths | None = None
    try:
        try:
            paths, runner_command = _prepare_attempt(
                config, job_id, attempts, command, resolved_cwd
            )
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if current.get(
                    "status"
                ) != "retrying" or not _job_operation_matches(
                    current, operation_id
                ):
                    raise RuntimeError(
                        f"job changed while preparing retry: {job_id}"
                    )
                current.update(
                    {
                        "pending_command_path": str(paths["command"]),
                        "pending_log_path": str(paths["log"]),
                        "pending_status_path": str(paths["status"]),
                    }
                )
            shell = await start_persistent_shell_execute(
                config,
                session_store,
                str(resolved_cwd),
                shell_name,
                runner_command,
                owner_session_id=session_id,
            )
        except Exception as exc:
            _remove_attempt_paths(paths)
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if current.get(
                    "status"
                ) == "retrying" and _job_operation_matches(
                    current, operation_id
                ):
                    pending_attempt = current.get("pending_attempt")
                    if pending_attempt is not None:
                        current["attempts"] = int(pending_attempt)
                    _clear_pending_retry(current)
                    _clear_job_operation(current)
                    completed = _utc()
                    current.update(
                        {
                            "status": "failed",
                            "updated_at": completed,
                            "completed_at": completed,
                            "exit_code": None,
                            "error": f"retry failed: {public_error_type(exc)}: {exc}",
                        }
                    )
            raise

        shell_data = shell.model_dump()
        changed_while_retrying = False
        try:
            with _store_transaction() as store:
                current = _find_session_job(store, session_id, job_id)
                if current.get(
                    "status"
                ) != "retrying" or not _job_operation_matches(
                    current, operation_id
                ):
                    changed_while_retrying = True
                else:
                    _adopt_pending_retry(current)
                    _clear_pending_retry(current)
                    _clear_job_operation(current)
                    started_at = _utc()
                    current.update(
                        {
                            "status": "running",
                            "cwd": str(resolved_cwd),
                            "shell_id": shell_data["shell_id"],
                            "backend": shell_data.get("backend"),
                            "updated_at": started_at,
                            "last_started_at": started_at,
                            "completed_at": None,
                            "exit_code": None,
                            "error": None,
                            "log_truncated": False,
                            "output_bytes": 0,
                        }
                    )
                public = _public_job(current)
        except Exception:
            with contextlib.suppress(Exception):
                await kill_persistent_shell_execute(
                    config, session_store, shell_data["shell_id"]
                )
            _remove_attempt_paths(paths)
            raise
        if changed_while_retrying:
            with contextlib.suppress(Exception):
                await kill_persistent_shell_execute(
                    config, session_store, shell_data["shell_id"]
                )
            _remove_attempt_paths(paths)
            raise RuntimeError(f"job changed while retrying: {job_id}")
        _remove_attempt_files(job_id, keep_attempt=attempts)
        audit(
            "job_retry",
            job_id=job_id,
            session=session_id,
            shell_id=shell_data["shell_id"],
            attempts=attempts,
        )
        return JobRetryOutput(**public.model_dump())
    finally:
        _discard_job_operation(operation_id)


async def lookup_job_attempt_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    request: ReservedJobAttemptRequest,
) -> ReservedJobAttemptReceipt:
    """Inspect only the exact attempt while the native Session lock is held."""
    session_store.admit_active_session(session_id)
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    with _store_transaction() as store:
        job = _find_session_job(store, session_id, request.job_id)
        if str(job.get("kind") or "shell") != "shell":
            raise ValueError("Reserved attempt requires a shell-backed Job")
        job = _refresh_job_status(job, active)
        receipt: dict[str, Any] = request.model_dump() | {
            "session_id": session_id
        }
        state = job_attempt_state(job, request.attempt, request.retry_key)
        if state != "matching":
            return ReservedJobAttemptReceipt(**receipt, state=state)
        return ReservedJobAttemptReceipt(
            **receipt, state="matching", job=_public_job(job)
        )


async def list_job_attempts_unlocked(
    config: ExecutorConfig,
    session_store: ToolSessionStore,
    session_id: str,
    requests: list[ReservedJobAttemptRequest],
) -> list[ReservedJobAttemptReceipt]:
    """Inspect requested retained attempts in one native snapshot, without logs."""
    session_store.admit_active_session(session_id)
    active = await authoritative_persistent_shell_ids_execute(
        config, session_store
    )
    receipts = []
    with _store_transaction() as store:
        for request in requests:
            try:
                job = _find_session_job(store, session_id, request.job_id)
            except KeyError:
                continue
            if str(job.get("kind") or "shell") != "shell":
                continue
            job = _refresh_job_status(job, active)
            if (
                job_attempt_state(job, request.attempt, request.retry_key)
                == "matching"
            ):
                receipts.append(
                    ReservedJobAttemptReceipt(
                        **request.model_dump(),
                        session_id=session_id,
                        state="matching",
                        job=compact_job(_public_job(job)),
                    )
                )
    return receipts
