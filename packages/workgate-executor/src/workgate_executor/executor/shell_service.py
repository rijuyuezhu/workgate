"""Executor-owned shell and persistent-terminal orchestration."""

from functools import partial
from typing import Any

from workgate_core.config.executor import ExecutorConfig
from workgate_protocol.protocol.executor import (
    JobInventorySummary,
    ReservedJobStartRequest,
    ReservedShellLookupRequest,
    ReservedShellLookupResult,
    ReservedShellStartRequest,
    ShellInventorySummary,
)
from workgate_protocol.schemas.result_models.shell import (
    ListPersistentShellsOutput,
)

from .errors import ExecutorResourceInventoryUnavailable
from .jobs import ExecutorJobService
from .shell.bash import bash_execute, run_python_code_execute
from .shell.shell import (
    authoritative_persistent_shell_ids_execute,
    kill_persistent_shell_execute,
    list_owned_persistent_shell_ids_execute,
    list_persistent_shells_execute,
    read_persistent_shell_output_execute,
    resize_persistent_shell_execute,
    send_persistent_shell_input_execute,
    start_persistent_shell_execute,
)
from .tool_session.lifecycle import session_lifecycle_lock
from .tool_session.store import ToolSessionStore


class ShellService:
    """Run shell operations from one resolved executor config and session store."""

    def __init__(self, config: ExecutorConfig, store: ToolSessionStore) -> None:
        self.config = config
        self.store = store
        self.jobs = ExecutorJobService(config, store)

    async def bash(
        self,
        args: dict[str, Any],
        *,
        reserved_job_id: str | None = None,
        preallocated_shell_id: str | None = None,
    ) -> Any:
        pty = bool(args.get("pty", False))
        return await bash_execute(
            self.config,
            self.store,
            str(args["session_id"]),
            str(args["command"]),
            str(args.get("cwd") or "."),
            args.get("timeout_s"),
            args.get("max_output_bytes"),
            args.get("env"),
            bool(args.get("async_", False)),
            pty,
            None if args.get("name") is None else str(args["name"]),
            job_start=partial(self.jobs.start, reserved_job_id=reserved_job_id)
            if reserved_job_id is not None
            else self.jobs.start,
            job_wait=self.jobs.wait,
            preallocated_shell_id=preallocated_shell_id,
            persist_on_timeout=args.get("persist_on_timeout", False),
            forbidden_shell_ids=(
                self.jobs.reserved_shell_ids() if pty else frozenset()
            ),
        )

    async def run_python_code(
        self,
        args: dict[str, Any],
        *,
        reserved_job_id: str | None = None,
        preallocated_shell_id: str | None = None,
    ) -> Any:
        pty = bool(args.get("pty", False))
        return await run_python_code_execute(
            self.config,
            self.store,
            str(args["session_id"]),
            str(args["code"]),
            str(args.get("cwd") or "."),
            args.get("timeout_s"),
            args.get("max_output_bytes"),
            args.get("env"),
            bool(args.get("async_", False)),
            pty,
            None if args.get("name") is None else str(args["name"]),
            job_start=partial(self.jobs.start, reserved_job_id=reserved_job_id)
            if reserved_job_id is not None
            else self.jobs.start,
            job_wait=self.jobs.wait,
            preallocated_shell_id=preallocated_shell_id,
            persist_on_timeout=args.get("persist_on_timeout", False),
            forbidden_shell_ids=(
                self.jobs.reserved_shell_ids() if pty else frozenset()
            ),
            python_executable=args.get("python_executable"),
        )

    async def start_reserved_job(
        self, session_id: str, args: dict[str, Any]
    ) -> Any:
        request = ReservedJobStartRequest.model_validate(args)
        payload = request.model_dump(
            exclude={"job_id", "tool"}, exclude_none=True
        )
        payload["session_id"] = session_id
        handler = self.bash if request.tool == "bash" else self.run_python_code
        return await handler(payload, reserved_job_id=request.job_id)

    async def start_reserved_shell(
        self, session_id: str, args: dict[str, Any]
    ) -> Any:
        request = ReservedShellStartRequest.model_validate(args)
        payload = request.model_dump(
            exclude={"shell_id", "tool"}, exclude_none=True
        )
        payload.update(session_id=session_id, pty=True)
        handler = self.bash if request.tool == "bash" else self.run_python_code
        return await handler(payload, preallocated_shell_id=request.shell_id)

    async def lookup_reserved_shell(
        self, session_id: str, args: dict[str, Any]
    ) -> ReservedShellLookupResult:
        request = ReservedShellLookupRequest.model_validate(args)
        async with session_lifecycle_lock(session_id):
            self.store.admit_active_session(session_id)
            owned = await list_owned_persistent_shell_ids_execute(
                self.config, self.store, session_id
            )
            if owned is None:
                raise RuntimeError("Persistent Shell ownership is uncertain")
            if request.shell_id in self.jobs.reserved_shell_ids():
                raise ValueError(
                    "Private Shell handle belongs to a tracked Job"
                )
            return ReservedShellLookupResult(
                session_id=session_id,
                shell_id=request.shell_id,
                present=request.shell_id in owned,
            )

    async def start(self, args: dict[str, Any]) -> Any:
        session_id = args.get("session_id")
        return await start_persistent_shell_execute(
            self.config,
            self.store,
            str(args.get("cwd") or "."),
            None if args.get("name") is None else str(args["name"]),
            None if args.get("command") is None else str(args["command"]),
            owner_session_id=None if session_id is None else str(session_id),
            forbidden_shell_ids=self.jobs.reserved_shell_ids(),
        )

    async def _require_owned(self, session_id: str, shell_id: str) -> set[str]:
        self.store.admit_active_session(session_id)
        owned = await list_owned_persistent_shell_ids_execute(
            self.config, self.store, session_id
        )
        if owned is None:
            raise RuntimeError(
                "persistent shell ownership is currently uncertain"
            )
        normalized = set(owned)
        if shell_id not in normalized:
            raise ValueError(
                f"shell_id {shell_id!r} is not owned by session {session_id!r}"
            )
        if shell_id in self.jobs.backing_shell_ids(frozenset({session_id})):
            raise ValueError(
                f"shell_id {shell_id!r} belongs to a tracked job; use the job companion"
            )
        return normalized

    async def send(self, args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        shell_id = str(args["shell_id"])
        await self._require_owned(session_id, shell_id)
        return await send_persistent_shell_input_execute(
            self.config,
            shell_id,
            str(args.get("input_text") or ""),
            bool(args.get("enter", True)),
        )

    async def resize(self, args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        shell_id = str(args["shell_id"])
        await self._require_owned(session_id, shell_id)
        return await resize_persistent_shell_execute(
            self.config, shell_id, int(args["cols"]), int(args["rows"])
        )

    async def read(self, args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        shell_id = str(args["shell_id"])
        await self._require_owned(session_id, shell_id)
        preserve_ansi = args.get("preserve_ansi", False)
        if not isinstance(preserve_ansi, bool):
            raise ValueError("preserve_ansi must be a boolean")
        return await read_persistent_shell_output_execute(
            self.config,
            shell_id,
            int(args.get("lines") or 200),
            preserve_ansi=preserve_ansi,
        )

    async def kill(self, args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        shell_id = str(args["shell_id"])
        await self._require_owned(session_id, shell_id)
        return await kill_persistent_shell_execute(
            self.config, self.store, shell_id
        )

    async def list(self, args: dict[str, Any]) -> ListPersistentShellsOutput:
        session_id = str(args["session_id"])
        self.store.admit_active_session(session_id)
        owned = await list_owned_persistent_shell_ids_execute(
            self.config, self.store, session_id
        )
        if owned is None:
            raise RuntimeError(
                "persistent shell ownership is currently uncertain"
            )
        output = await list_persistent_shells_execute(self.config, self.store)
        job_shells = self.jobs.backing_shell_ids(frozenset({session_id}))
        owned_set = set(owned) - job_shells
        return ListPersistentShellsOutput(
            shells=[
                shell for shell in output.shells if shell.shell_id in owned_set
            ]
        )

    async def reconnect_inventory(
        self, session_ids: frozenset[str]
    ) -> tuple[
        tuple[ShellInventorySummary, ...],
        tuple[JobInventorySummary, ...],
    ]:
        """Return one complete authoritative snapshot for reconnect hello."""
        jobs, job_shells = await self.jobs.reconnect_inventory(session_ids)
        public_shell_ids = {
            shell_id
            for session in self.store.list_sessions()
            if session.session_id in session_ids
            for shell_id in session.persistent_shell_ids
            if shell_id not in job_shells
        }
        if not public_shell_ids:
            return (), jobs
        active = await authoritative_persistent_shell_ids_execute(
            self.config, self.store
        )
        if active is None:
            raise ExecutorResourceInventoryUnavailable(
                "persistent shell inventory is currently non-authoritative"
            )
        shells = [
            ShellInventorySummary(
                shell_id=shell_id,
                session_id=session.session_id,
            )
            for session in self.store.list_sessions()
            if session.session_id in session_ids
            for shell_id in session.persistent_shell_ids
            if shell_id in active and shell_id not in job_shells
        ]
        shells.sort(key=lambda row: (str(row.session_id), row.shell_id))
        return tuple(shells), jobs

    async def list_all(self) -> ListPersistentShellsOutput:
        """List executor-local WebUI shells without private job runners."""
        output = await list_persistent_shells_execute(self.config, self.store)
        reserved = self.jobs.reserved_shell_ids()
        return ListPersistentShellsOutput(
            shells=[
                shell
                for shell in output.shells
                if shell.shell_id not in reserved
            ]
        )

    def _require_ui_shell_allowed(self, shell_id: str) -> str:
        if shell_id in self.jobs.reserved_shell_ids():
            raise ValueError(
                f"shell_id {shell_id!r} belongs to a tracked job; use the job companion"
            )
        return shell_id

    async def stop_owned(self, session_id: str) -> list[str]:
        """Stop every persistent shell durably owned by one executor session."""
        discovered = await list_owned_persistent_shell_ids_execute(
            self.config, self.store, session_id
        )
        if discovered is None:
            raise RuntimeError(
                "persistent shell ownership could not be determined; refusing "
                "to remove the session"
            )
        self.store.reconcile_session_persistent_shells(
            session_id, set(discovered)
        )
        stopped: list[str] = []
        for shell_id in tuple(dict.fromkeys(discovered)):
            current = await list_owned_persistent_shell_ids_execute(
                self.config, self.store, session_id
            )
            if current is None:
                raise RuntimeError(
                    "persistent shell ownership could not be determined; "
                    "refusing to remove the session"
                )
            if shell_id not in current:
                self.store.reconcile_session_persistent_shells(
                    session_id, set(current)
                )
                continue
            result = await kill_persistent_shell_execute(
                self.config, self.store, shell_id
            )
            if not result.killed:
                active = await authoritative_persistent_shell_ids_execute(
                    self.config, self.store
                )
                if active is None or shell_id in active:
                    raise RuntimeError(
                        f"persistent shell could not be stopped: {shell_id}: "
                        f"{result.stderr or 'unknown backend error'}"
                    )
            stopped.append(shell_id)
        return stopped

    async def start_unowned(self, args: dict[str, Any]) -> Any:
        """Start an executor-local WebUI shell without public session ownership."""
        return await start_persistent_shell_execute(
            self.config,
            self.store,
            str(args.get("cwd") or "."),
            None if args.get("name") is None else str(args["name"]),
            None if args.get("command") is None else str(args["command"]),
            forbidden_shell_ids=self.jobs.reserved_shell_ids(),
        )

    async def read_unowned(self, args: dict[str, Any]) -> Any:
        shell_id = self._require_ui_shell_allowed(str(args["shell_id"]))
        return await read_persistent_shell_output_execute(
            self.config,
            shell_id,
            int(args.get("lines") or 200),
            preserve_ansi=True,
        )

    async def kill_unowned(self, args: dict[str, Any]) -> Any:
        shell_id = self._require_ui_shell_allowed(str(args["shell_id"]))
        return await kill_persistent_shell_execute(
            self.config, self.store, shell_id
        )
