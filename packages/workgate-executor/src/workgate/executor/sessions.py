"""Executor-authoritative execution-session resources for protocol v2."""

from pathlib import Path
from typing import TYPE_CHECKING, Any

from workgate_core.config.executor import ExecutorConfig
from workgate_core.jobs.state import CONFIRMED_TERMINAL_STATUSES
from workgate_protocol.protocol.executor import SessionInventorySummary

from .errors import ExecutorOperationFailure
from .fs.fs_runner import BlockingFilesystemRunner
from .path import resolve_default_workdir, resolve_path
from .session_orientation import change_session_workdir, session_output
from .shell_service import ShellService
from .tool_session.lifecycle import session_lifecycle_lock
from .tool_session.store import ToolSessionStore, UnknownAgentSessionError

if TYPE_CHECKING:
    from .browser import BrowserService
    from .gui import GuiService


class ExecutorSessionService:
    """Own execution-session IDs and their executor-side durable state."""

    def __init__(
        self,
        config: ExecutorConfig,
        store: ToolSessionStore,
        shell: ShellService,
        browser: BrowserService | None = None,
        gui: GuiService | None = None,
        *,
        fs_runner: BlockingFilesystemRunner | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._shell = shell
        self._browser = browser
        self._gui = gui
        self._fs_runner = (
            fs_runner if fs_runner is not None else BlockingFilesystemRunner()
        )

    def inventory(self) -> tuple[SessionInventorySummary, ...]:
        """Return the complete final-session inventory for hello reconciliation."""
        return tuple(
            self._summary(
                session.session_id,
                session.workdir,
                cleanup_metadata=(
                    session.updated_at,
                    bool(session.persistent_shell_ids),
                    has_jobs,
                ),
            )
            for session, has_jobs in self._store.list_sessions_with_job_protection()
            if session.session_id.startswith("sess_")
        )

    def lookup(self, session_id: str) -> SessionInventorySummary | None:
        """Return one positive read-only execution-session observation, if present."""
        try:
            session = self._store.require_session(session_id)
        except UnknownAgentSessionError:
            return None
        return self._summary(session.session_id, session.workdir)

    async def create(
        self,
        session_id: str,
        *,
        workdir: str | None,
        label: str | None,
    ) -> Any:
        """Create one executor session under the control-allocated session ID."""
        resolved = await self._fs_runner.run(
            self._resolve_workdir, workdir, op="session.resolve_workdir"
        )
        try:
            session = self._store.create_session(
                session_id=session_id,
                workdir=resolved,
                label=label,
            )
            return await self._fs_runner.run(
                session_output,
                self._config,
                session,
                op="session.orientation",
            )
        except BaseException as exc:
            if self._confirm_absent_after_failed_create(session_id):
                raise ExecutorOperationFailure(
                    "session_create_absent", str(exc) or type(exc).__name__
                ) from exc
            raise ExecutorOperationFailure(
                "session_create_unconfirmed",
                "session creation failed and executor could not confirm absence",
            ) from exc

    async def terminate(self, session_id: str) -> dict[str, Any]:
        """Converge one execution session to desired absence idempotently."""
        try:
            async with session_lifecycle_lock(session_id):
                self._store.prepare_session_termination(session_id)
                stopped_browsers = (
                    []
                    if self._browser is None
                    else await self._browser.close_owned(session_id)
                )
                if self._gui is not None:
                    await self._gui.discard_owner(session_id)
                stopped_jobs = await self._stop_owned_jobs(session_id)
                stopped_shells = await self._shell.stop_owned(session_id)
                self._store.end_session(session_id)
        except UnknownAgentSessionError:
            return {"session_id": session_id, "absent": True}
        return {
            "session_id": session_id,
            "absent": True,
            "stopped_jobs": stopped_jobs,
            "stopped_shells": stopped_shells,
            "stopped_browsers": stopped_browsers,
        }

    async def _stop_owned_jobs(self, session_id: str) -> list[str]:
        """Stop executor-owned shell jobs before the session is removed."""
        listed = await self._shell.jobs.list_unlocked(
            session_id, include_finished=True
        )
        stopped: list[str] = []
        for job in listed.jobs:
            if job.status in CONFIRMED_TERMINAL_STATUSES:
                continue
            result = await self._shell.jobs.stop_unlocked(
                session_id, job.job_id
            )
            if (
                result.killed
                or result.job.status in CONFIRMED_TERMINAL_STATUSES
            ):
                stopped.append(job.job_id)
                continue
            raise RuntimeError(
                "tracked job could not be confirmed stopped: "
                f"{job.job_id}: status={result.job.status!r}"
            )
        return stopped

    async def change_workdir(self, session_id: str, workdir: str) -> Any:
        """Resolve against the executor default, then mutate cwd crash-safely."""
        resolved = await self._fs_runner.run(
            self._resolve_workdir, workdir, op="session.resolve_workdir"
        )
        async with session_lifecycle_lock(session_id):
            return await self._fs_runner.run(
                change_session_workdir,
                self._config,
                self._store,
                session_id,
                str(resolved),
                op="session.change_workdir",
            )

    def _resolve_workdir(self, workdir: str | None) -> Path:
        base = resolve_default_workdir(self._config.default_workdir)
        if workdir is None:
            return base
        resolved = resolve_path(
            workdir,
            base=base,
            must_exist=True,
        )
        if not resolved.is_dir():
            raise NotADirectoryError(str(resolved))
        return resolved

    def _confirm_absent_after_failed_create(self, session_id: str) -> bool:
        try:
            self._store.require_session(session_id)
        except UnknownAgentSessionError:
            return True
        try:
            self._store.end_session(session_id)
        except Exception:
            return False
        try:
            self._store.require_session(session_id)
        except UnknownAgentSessionError:
            return True
        return False

    def _summary(
        self,
        session_id: str,
        workdir: str,
        *,
        cleanup_metadata: tuple[float, bool, bool] | None = None,
    ) -> SessionInventorySummary:
        last_active_at, has_shells, has_jobs = (
            self._store.session_cleanup_metadata(session_id)
            if cleanup_metadata is None
            else cleanup_metadata
        )
        if has_shells:
            session = self._store.require_session(session_id)
            backing_shells = self._shell.jobs.backing_shell_ids(
                frozenset({session_id})
            )
            has_shells = any(
                shell_id not in backing_shells
                for shell_id in session.persistent_shell_ids
            )
        return SessionInventorySummary(
            session_id=session_id,
            workdir=workdir,
            last_active_at=last_active_at,
            has_persistent_shells=has_shells,
            has_active_jobs=has_jobs,
        )
