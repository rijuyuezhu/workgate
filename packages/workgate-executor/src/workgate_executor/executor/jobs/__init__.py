"""Executor-owned shell-job orchestration."""

import asyncio
import time
from typing import Any

from workgate_core.config.executor import ExecutorConfig
from workgate_core.jobs.persistence import TERMINAL_STATUSES, attempt_paths
from workgate_core.jobs.state import CONFIRMED_TERMINAL_STATUSES
from workgate_core.jobs.status import _read_status_path
from workgate_core.platform.host import HostOS, host_os
from workgate_protocol.protocol.executor import (
    JobInventorySummary,
    ReservedJobAttemptBatchRequest,
    ReservedJobAttemptRequest,
    ReservedJobLookupRequest,
)
from workgate_protocol.schemas.result_models.jobs import (
    JobListOutput,
    JobOutput,
    JobRetryOutput,
    JobStartOutput,
    JobStopOutput,
    JobTailOutput,
    ReservedJobAttemptReceipt,
    ReservedJobCancelReceipt,
)

from ..errors import ExecutorResourceInventoryUnavailable
from ..tool_session.lifecycle import session_lifecycle_lock
from ..tool_session.store import ToolSessionStore
from . import shell as shell_jobs


class ExecutorJobService:
    """Own shell-backed tracked jobs for one executor runtime."""

    def __init__(self, config: ExecutorConfig, store: ToolSessionStore) -> None:
        self.config = config
        self.store = store

    async def start(
        self,
        session_id: str,
        command: str,
        cwd: str = ".",
        name: str | None = None,
        *,
        script_path: str | None = None,
        reserved_job_id: str | None = None,
    ) -> JobStartOutput:
        async with session_lifecycle_lock(session_id):
            return await self.start_unlocked(
                session_id,
                command,
                cwd=cwd,
                name=name,
                script_path=script_path,
                reserved_job_id=reserved_job_id,
            )

    async def start_unlocked(
        self,
        session_id: str,
        command: str,
        cwd: str = ".",
        name: str | None = None,
        *,
        script_path: str | None = None,
        reserved_job_id: str | None = None,
    ) -> JobStartOutput:
        return await shell_jobs.start_shell_job_unlocked(
            self.config,
            self.store,
            session_id,
            command,
            cwd=cwd,
            name=name,
            script_path=script_path,
            reserved_job_id=reserved_job_id,
        )

    async def list(
        self, session_id: str, include_finished: bool = True
    ) -> JobListOutput:
        async with session_lifecycle_lock(session_id):
            return await self.list_unlocked(session_id, include_finished)

    async def list_unlocked(
        self, session_id: str, include_finished: bool = True
    ) -> JobListOutput:
        return await shell_jobs.list_shell_jobs_unlocked(
            self.config,
            self.store,
            session_id,
            include_finished=include_finished,
        )

    async def tail(
        self, session_id: str, job_id: str, lines: int = 200
    ) -> JobTailOutput:
        async with session_lifecycle_lock(session_id):
            return await shell_jobs.tail_shell_job_unlocked(
                self.config,
                self.store,
                session_id,
                job_id,
                lines,
            )

    async def wait(
        self, session_id: str, job_id: str, timeout_s: float
    ) -> JobTailOutput:
        """Wait for a job's completion receipt; the job itself is never cancelled."""
        snapshot = await self.tail(session_id, job_id, lines=0)
        if snapshot.job.status in TERMINAL_STATUSES:
            return snapshot
        receipt = attempt_paths(job_id, snapshot.job.attempts)["status"]
        deadline = time.monotonic() + timeout_s
        while _read_status_path(receipt) is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.2, remaining))
        return await self.tail(session_id, job_id, lines=0)

    async def stop(self, session_id: str, job_id: str) -> JobStopOutput:
        async with session_lifecycle_lock(session_id):
            return await self.stop_unlocked(session_id, job_id)

    async def stop_unlocked(
        self, session_id: str, job_id: str
    ) -> JobStopOutput:
        return await shell_jobs.stop_shell_job_unlocked(
            self.config, self.store, session_id, job_id
        )

    async def retry(self, session_id: str, job_id: str) -> JobRetryOutput:
        async with session_lifecycle_lock(session_id):
            return await shell_jobs.retry_shell_job_unlocked(
                self.config, self.store, session_id, job_id
            )

    async def reserved_attempt(
        self, session_id: str, args: dict[str, Any], *, operation: str
    ) -> ReservedJobAttemptReceipt:
        """Private retry/lookup/cleanup using the existing native lifecycle lock."""
        lines = 200
        if operation == "lookup":
            lookup = ReservedJobLookupRequest.model_validate(args)
            lines = lookup.lines
            request = ReservedJobAttemptRequest.model_validate(
                lookup.model_dump(exclude={"lines"})
            )
        else:
            request = ReservedJobAttemptRequest.model_validate(args)
        async with session_lifecycle_lock(session_id):
            if operation == "retry":
                if request.retry_key is None:
                    raise ValueError("Reserved retry requires a retry key")
                try:
                    result = await shell_jobs.retry_shell_job_unlocked(
                        self.config,
                        self.store,
                        session_id,
                        request.job_id,
                        reservation=request,
                    )
                except shell_jobs.ReservedJobRetryRejected:
                    return ReservedJobAttemptReceipt(
                        **request.model_dump(),
                        session_id=session_id,
                        state="rejected",
                    )
                return ReservedJobAttemptReceipt(
                    **request.model_dump(),
                    session_id=session_id,
                    state="matching",
                    job=result,
                )
            receipt = await shell_jobs.lookup_job_attempt_unlocked(
                self.config,
                self.store,
                session_id,
                request,
            )
            if receipt.state == "matching":
                if operation == "cancel":
                    result = await self.stop_unlocked(
                        session_id, request.job_id
                    )
                    return ReservedJobCancelReceipt.model_validate(
                        receipt.model_dump()
                        | {"job": result.job, "stop": result}
                    )
                tail = await shell_jobs.tail_shell_job_unlocked(
                    self.config, self.store, session_id, request.job_id, lines
                )
                return receipt.model_copy(
                    update={"job": tail.job, "output": tail.output}
                )
            return receipt

    async def list_reserved_attempts(
        self, session_id: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        request = ReservedJobAttemptBatchRequest.model_validate(args)
        async with session_lifecycle_lock(session_id):
            receipts = await shell_jobs.list_job_attempts_unlocked(
                self.config, self.store, session_id, request.attempts
            )
        return {
            "receipts": [
                receipt.model_dump(mode="json") for receipt in receipts
            ]
        }

    async def reconcile(self) -> bool:
        return await shell_jobs.reconcile_shell_jobs_execute(
            self.config, self.store
        )

    async def reconnect_inventory(
        self, session_ids: frozenset[str]
    ) -> tuple[tuple[JobInventorySummary, ...], frozenset[str]]:
        """Return authoritative retained jobs plus their private backing shells."""
        jobs, shell_ids = shell_jobs.shell_job_inventory_snapshot(session_ids)
        if all(
            row.status in CONFIRMED_TERMINAL_STATUSES
            or (row.status == "lost" and row._shell_absence_confirmed)
            for row in jobs
        ):
            # Already-proven missing shells need no repeated full job inventory.
            # Keep unconfirmed lost rows on the authoritative recheck path.
            return jobs, shell_ids
        # Windows ConPTY shells are process-owned: after service restart no
        # old shell can survive. Do not lock every historical session merely
        # to recheck already terminal (including lost) jobs during first hello.
        if host_os() is HostOS.WINDOWS and all(
            row.status in TERMINAL_STATUSES for row in jobs
        ):
            from workgate_core.platform.windows_conpty import conpty_registry

            if not conpty_registry().active():
                return jobs, shell_ids
        if not await self.reconcile():
            raise ExecutorResourceInventoryUnavailable(
                "background job inventory is currently non-authoritative"
            )
        return shell_jobs.shell_job_inventory_snapshot(session_ids)

    def backing_shell_ids(self, session_ids: frozenset[str]) -> frozenset[str]:
        """Return private shell ids retained for executor job attempts."""
        _jobs, shell_ids = shell_jobs.shell_job_inventory_snapshot(session_ids)
        return shell_ids

    def reserved_shell_ids(self) -> frozenset[str]:
        """Return executor-global shell ids reserved by retained job rows."""
        return shell_jobs.shell_job_reserved_shell_ids()

    async def execute(self, args: dict[str, Any]) -> JobOutput:
        """Execute one public executor-side shell-job companion operation."""
        session_id = str(args["session_id"])
        list_jobs = bool(args.get("list_jobs", False))
        poll = _optional_string_list(args.get("poll"))
        cancel = _optional_string_list(args.get("cancel"))
        retry = _optional_string_list(args.get("retry"))
        include_finished = bool(args.get("include_finished", True))
        lines = int(args.get("lines") or 200)

        selected = [poll is not None, cancel is not None, retry is not None]
        if list_jobs and any(selected):
            raise ValueError(
                "list_jobs cannot be combined with poll, cancel, or retry"
            )
        if sum(selected) > 1:
            raise ValueError("poll, cancel, and retry are mutually exclusive")

        if list_jobs or not any(selected):
            result = await self.list(session_id, include_finished)
            return JobOutput(
                operation="list",
                jobs=result.jobs,
                counts=result.counts,
                message=(
                    "No tracked jobs in this session."
                    if not result.jobs
                    else "Tracked job snapshot for this session."
                ),
            )

        if poll is not None:
            outputs = [
                await self.tail(session_id, job_id, lines) for job_id in poll
            ]
            return JobOutput(operation="poll", outputs=outputs)

        if cancel is not None:
            cancelled = [
                await self.stop(session_id, job_id) for job_id in cancel
            ]
            return JobOutput(operation="cancel", cancelled=cancelled)

        retried = [
            await self.retry(session_id, job_id) for job_id in retry or []
        ]
        return JobOutput(operation="retry", retried=retried)


def _optional_string_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("job id collection must be a list")
    return [str(item) for item in value]
