"""Shell command primitives and persistent session operation helpers."""

import asyncio
import contextlib
import contextvars
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any

from workgate_core.audit import audit
from workgate_core.config.executor import ExecutorConfig
from workgate_core.platform.host import HostOS, host_os
from workgate_core.platform.posix.tmux import (
    require_tmux,
    resolve_tmux,
    tmux_env_overrides,
)
from workgate_core.platform.process import (
    new_process_group_kwargs,
    terminate_process_tree,
)
from workgate_core.platform.shell import (
    default_shell,
    shell_env_prefix,
    shell_join_argv,
)
from workgate_core.utils.processes import (
    user_subprocess_env,
    user_subprocess_env_name_blocked,
)
from workgate_protocol.errors import (
    PublicToolValueError,
    ShellExecutableNotFoundError,
    process_start_not_found_error,
)
from workgate_protocol.protocol.ids import is_reserved_shell_id
from workgate_protocol.protocol.terminal import (
    PERSISTENT_SHELL_MAX_COLUMNS,
    PERSISTENT_SHELL_MAX_ROWS,
    PERSISTENT_SHELL_MIN_COLUMNS,
    PERSISTENT_SHELL_MIN_ROWS,
)
from workgate_protocol.schemas.result_models.shell import (
    CommandResult,
    KillPersistentShellOutput,
    ListPersistentShellsOutput,
    ReadPersistentShellOutput,
    ResizePersistentShellOutput,
    RunShellCommandOutput,
    SendPersistentShellInputOutput,
    StartPersistentShellOutput,
)

from ..path import (
    display_path,
    resolve_default_workdir,
    resolve_path,
)
from ..tool_session.lifecycle import cross_process_lock
from ..tool_session.store import ToolSessionStore
from .bounded_runner import bounded_runner_argv

GRACEFUL_TERMINATION_TIMEOUT_S = 5
KILL_TERMINATION_TIMEOUT_S = 2
READER_DRAIN_TIMEOUT_S = 2
TOOL_WATCHDOG_SCHEDULING_MARGIN_S = 1
SHELL_TIMEOUT_CLEANUP_GRACE_S = (
    GRACEFUL_TERMINATION_TIMEOUT_S
    + KILL_TERMINATION_TIMEOUT_S
    + READER_DRAIN_TIMEOUT_S
    + TOOL_WATCHDOG_SCHEDULING_MARGIN_S
)
SHELL_TIMEOUT_CLEANUP_TOOL_NAMES = frozenset({"bash", "run_python_code"})
INTERNAL_SHELL_DEFAULT_TIMEOUT_S = 60
INTERNAL_SHELL_MAX_TIMEOUT_S = 3600
_COMMAND_SEMAPHORE: asyncio.Semaphore | None = None
_COMMAND_SEMAPHORE_SIZE: int | None = None
_PERSISTENT_SHELL_CREATION_LOCK: asyncio.Lock | None = None
_PERSISTENT_SHELL_ADMISSION_OWNER = contextvars.ContextVar[object | None](
    "persistent_shell_admission_owner", default=None
)
_PERSISTENT_SHELL_PRESERVE_IDS = contextvars.ContextVar(
    "persistent_shell_preserve_ids", default=frozenset()
)
_TMUX_OWNER_OPTION = "@workgate-session-id"


class PersistentShellCleanupUncertainError(RuntimeError):
    """A failed persistent-shell start may still have a live backend process."""


def _is_frozen_app() -> bool:
    """Return whether this process is running from a frozen app bundle."""
    return bool(getattr(sys, "frozen", False) or getattr(sys, "_MEIPASS", None))


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class TailBuffer:
    """Accumulate bounded process output while tracking how many bytes were dropped from the head."""

    keep_bytes: int
    """Maximum number of output bytes retained in memory."""
    data: bytearray
    """Buffered tail bytes retained from process output."""
    total_bytes: int = 0
    """Total bytes observed before tail truncation."""

    def append(self, chunk: bytes) -> None:
        """Append bytes to the tail buffer and discard the oldest data beyond the configured limit."""
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self.data.extend(chunk)
        overflow = len(self.data) - self.keep_bytes
        if overflow > 0:
            del self.data[:overflow]

    @property
    def truncated(self) -> bool:
        """Report whether any output was dropped while enforcing the buffer limit."""
        return self.total_bytes > len(self.data)


def _shared_tail_bytes(
    stdout: bytes, stderr: bytes, limit: int
) -> tuple[bytes, bytes, bool]:
    """Fit two stream tails into one byte budget without wasting idle-stream capacity."""
    total = len(stdout) + len(stderr)
    if total <= limit:
        return stdout, stderr, False

    stdout_keep = min(len(stdout), limit // 2)
    stderr_keep = min(len(stderr), limit // 2)
    remaining = limit - stdout_keep - stderr_keep
    if remaining > 0:
        stdout_extra = min(remaining, len(stdout) - stdout_keep)
        stdout_keep += stdout_extra
        remaining -= stdout_extra
    if remaining > 0:
        stderr_keep += min(remaining, len(stderr) - stderr_keep)

    return (
        stdout[-stdout_keep:] if stdout_keep else b"",
        stderr[-stderr_keep:] if stderr_keep else b"",
        True,
    )


def _effective_shell_default_timeout_s(config: ExecutorConfig) -> int:
    """Return the effective internal shell default timeout."""
    return max(
        1,
        INTERNAL_SHELL_DEFAULT_TIMEOUT_S,
        config.run_shell_default_timeout_s,
    )


def _effective_shell_max_timeout_s(config: ExecutorConfig) -> int:
    """Return the effective internal shell timeout cap."""
    return max(1, INTERNAL_SHELL_MAX_TIMEOUT_S, config.run_shell_max_timeout_s)


def clamp_timeout(config: ExecutorConfig, timeout_s: int | None) -> int:
    """Clamp requested internal command timeouts to the effective server bounds."""
    timeout = timeout_s or _effective_shell_default_timeout_s(config)
    return max(1, min(timeout, _effective_shell_max_timeout_s(config)))


def run_shell_command_timeout(
    config: ExecutorConfig, timeout_s: int | None
) -> int:
    """Resolve bounded shell command timeout from configured defaults and caps."""
    default = max(1, config.run_shell_default_timeout_s)
    cap = max(1, config.run_shell_max_timeout_s)
    if timeout_s is not None and timeout_s > cap:
        raise PublicToolValueError(
            f"timeout_s must be <= {cap} seconds for bounded shell commands; "
            "use bash async or PTY mode for long-running or streaming commands"
        )
    return max(1, min(timeout_s or default, cap))


def _effective_output_limit(
    config: ExecutorConfig, max_output_bytes: int | None = None
) -> int:
    """Resolve the output byte limit requested by a caller against server-wide maximums."""
    configured = max(1, config.max_output_bytes)
    if max_output_bytes is None:
        return configured
    return max(1, min(max_output_bytes, configured))


def _command_semaphore(config: ExecutorConfig) -> asyncio.Semaphore:
    """Return the process-wide semaphore that limits concurrent shell commands."""
    global _COMMAND_SEMAPHORE, _COMMAND_SEMAPHORE_SIZE
    size = max(1, config.max_concurrent_commands)
    if _COMMAND_SEMAPHORE is None or size != _COMMAND_SEMAPHORE_SIZE:
        _COMMAND_SEMAPHORE = asyncio.Semaphore(size)
        _COMMAND_SEMAPHORE_SIZE = size
    return _COMMAND_SEMAPHORE


def _persistent_shell_creation_lock() -> asyncio.Lock:
    """Serialize persistent-shell capacity checks and creation."""
    global _PERSISTENT_SHELL_CREATION_LOCK
    if _PERSISTENT_SHELL_CREATION_LOCK is None:
        _PERSISTENT_SHELL_CREATION_LOCK = asyncio.Lock()
    return _PERSISTENT_SHELL_CREATION_LOCK


@contextlib.asynccontextmanager
async def _persistent_shell_admission_lock():
    """Hold the backend admission lock once for the current task."""
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError(
            "persistent shell admission requires an asyncio task"
        )
    if _PERSISTENT_SHELL_ADMISSION_OWNER.get() is task:
        yield
        return
    backend = "conpty" if host_os() is HostOS.WINDOWS else "tmux"
    async with cross_process_lock("persistent-shell-admission", backend):
        token = _PERSISTENT_SHELL_ADMISSION_OWNER.set(task)
        try:
            yield
        finally:
            _PERSISTENT_SHELL_ADMISSION_OWNER.reset(token)


def _subprocess_env(
    config: ExecutorConfig, *, internal_runner: bool = False
) -> dict[str, str]:
    """Sanitize user commands; retain bundled libraries for an internal runner."""
    return user_subprocess_env(
        blocked_names=config.subprocess_env_blocklist,
        blocked_prefixes=config.subprocess_env_blocked_prefixes,
        frozen=_is_frozen_app() and not internal_runner,
    )


def _effective_shell_executable(config: ExecutorConfig) -> str:
    """Resolve the configured POSIX shell."""
    return str(config.shell_executable).strip() or (
        default_shell()
        if os.name == "nt"
        else os.environ.get("SHELL") or "/bin/sh"
    )


def _shell_join_argv(argv: list[str], *, shell: str | None = None) -> str:
    return shell_join_argv(argv, shell=shell or default_shell())


def _effective_python_executable(config: ExecutorConfig) -> str:
    return str(config.python_bin).strip() or sys.executable


def _validated_env_overrides(
    config: ExecutorConfig, env: dict[str, str] | None
) -> dict[str, str]:
    """Validate caller overrides without allowing executor policy bypass."""
    if not env:
        return {}
    normalized: dict[str, str] = {}
    for name, value in env.items():
        if not _ENV_NAME_RE.match(name):
            raise ValueError(f"Invalid environment variable name: {name!r}")
        if user_subprocess_env_name_blocked(
            name,
            blocked_names=config.subprocess_env_blocklist,
            blocked_prefixes=config.subprocess_env_blocked_prefixes,
        ):
            raise ValueError(
                f"Environment variable is blocked by executor policy: {name}"
            )
        normalized[name] = str(value)
    return normalized


def _command_with_env(
    config: ExecutorConfig, command: str, env: dict[str, str] | None
) -> str:
    """Prefix PTY/job commands with shell-native environment assignments."""
    overrides = _validated_env_overrides(config, env)
    if not overrides:
        return command
    return shell_env_prefix(
        _effective_shell_executable(config), command, overrides
    )


def _bounded_runner_argv(shell: str, command: str) -> list[str]:
    """Use the gated internal runner on all platforms."""
    return bounded_runner_argv(shell, command)


async def _spawn_process(
    config: ExecutorConfig,
    command: str,
    cwd: str,
    env: dict[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """Start a bounded shell command under host-native descendant containment."""
    shell = _effective_shell_executable(config)
    child_env = _subprocess_env(config, internal_runner=True)
    child_env.update(_validated_env_overrides(config, env))
    shell_candidate = shell
    if not os.path.isabs(shell) and os.path.dirname(shell):
        shell_candidate = os.path.abspath(os.path.join(cwd, shell))
    resolved_shell = shutil.which(shell_candidate, path=child_env.get("PATH"))
    if resolved_shell is None:
        raise ShellExecutableNotFoundError(
            shell,
            command,
            cwd,
            "configured shell executable was not found or is not executable",
        )
    try:
        argv = _bounded_runner_argv(resolved_shell, command)
        if host_os() is HostOS.WINDOWS:
            from workgate_core.platform.windows_job import spawn_bounded_runner

            return await spawn_bounded_runner(argv, cwd=cwd, env=child_env)
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=child_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **new_process_group_kwargs(),
        )
    except FileNotFoundError as exc:
        raise process_start_not_found_error(
            exc,
            executable=shell,
            command=command,
            cwd=cwd,
        ) from exc


async def _read_stream_tail(
    stream: asyncio.StreamReader | None, tail: TailBuffer
) -> None:
    """Continuously read a process stream into a bounded tail buffer."""
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        tail.append(chunk)


async def _terminate_bounded_process(proc: asyncio.subprocess.Process) -> str:
    """Apply the Executor timeout budget through native process cleanup."""
    return await terminate_process_tree(
        proc,
        graceful_timeout_s=GRACEFUL_TERMINATION_TIMEOUT_S,
        kill_timeout_s=KILL_TERMINATION_TIMEOUT_S,
    )


async def _await_process_start(
    awaitable,
) -> tuple[asyncio.subprocess.Process | None, bool]:
    """Register the process handle before allowing cancellation to unwind."""
    task = asyncio.create_task(awaitable)
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True


async def _finish_reader_tasks(
    tasks: list[asyncio.Task[None]], timeout_s: float = READER_DRAIN_TIMEOUT_S
) -> None:
    """Let stream-reader tasks drain briefly before cancelling unfinished readers."""
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout_s)
    except TimeoutError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_shell(
    config: ExecutorConfig,
    command: str,
    cwd: str = ".",
    timeout_s: int | None = None,
    max_output_bytes: int | None = None,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Execute a shell command under explicit executor-owned policy."""
    resolved_cwd = resolve_path(
        cwd,
        base=resolve_default_workdir(config.default_workdir),
        must_exist=True,
    )
    start = time.time()
    audit("run_shell_command_start", command=command, cwd=str(resolved_cwd))
    timeout = clamp_timeout(config, timeout_s)

    proc: asyncio.subprocess.Process | None = None
    timed_out = False
    termination_error = ""
    output_limit = _effective_output_limit(config, max_output_bytes)
    stdout_tail = TailBuffer(output_limit, bytearray())
    stderr_tail = TailBuffer(output_limit, bytearray())
    reader_tasks: list[asyncio.Task[None]] = []

    async def spawn_and_wait() -> None:
        nonlocal proc
        proc, cancelled = await _await_process_start(
            _spawn_process(config, command, str(resolved_cwd), env)
        )
        # A child may have produced output before its handle was registered.
        # Start draining both pipes even if registration outlasted the deadline.
        if proc is not None:
            reader_tasks.extend(
                [
                    asyncio.create_task(
                        _read_stream_tail(proc.stdout, stdout_tail)
                    ),
                    asyncio.create_task(
                        _read_stream_tail(proc.stderr, stderr_tail)
                    ),
                ]
            )
        if cancelled:
            raise asyncio.CancelledError
        assert proc is not None
        try:
            await proc.wait()
        finally:
            if host_os() is HostOS.WINDOWS:
                from workgate_core.platform.windows_job import close_process_job

                close_process_job(proc)

    semaphore = _command_semaphore(config)
    acquired = False
    try:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
            acquired = True
            elapsed = max(0.0, time.time() - start)
            remaining_timeout = max(0.001, timeout - elapsed)
            await asyncio.wait_for(spawn_and_wait(), timeout=remaining_timeout)
        except TimeoutError:
            timed_out = True
            if proc is None:
                reader_tasks = []
                termination_error = "Timed out while starting subprocess"
            else:
                termination_error = await _terminate_bounded_process(proc)
        except asyncio.CancelledError:
            if proc is not None:
                await asyncio.shield(_terminate_bounded_process(proc))
            raise
    finally:
        if acquired:
            semaphore.release()

    if reader_tasks:
        await _finish_reader_tasks(reader_tasks)
    if termination_error:
        stderr_tail.append(termination_error.encode())

    stdout_b, stderr_b, total_truncated = _shared_tail_bytes(
        bytes(stdout_tail.data), bytes(stderr_tail.data), output_limit
    )
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    truncated = (
        stdout_tail.truncated or stderr_tail.truncated or total_truncated
    )
    duration_ms = int((time.time() - start) * 1000)
    result = CommandResult(
        ok=(proc is not None and proc.returncode == 0 and not timed_out),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        cwd=display_path(
            resolved_cwd, resolve_default_workdir(config.default_workdir)
        ),
        command=command,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
    )
    audit(
        "run_shell_command_end",
        command=command,
        cwd=str(resolved_cwd),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        truncated=truncated,
    )
    return result


async def run_shell_command_execute(
    config: ExecutorConfig,
    command: str,
    cwd: str = ".",
    timeout_s: int | None = None,
    max_output_bytes: int | None = None,
    env: dict[str, str] | None = None,
) -> RunShellCommandOutput:
    """Execute a bounded shell command under explicit executor-owned policy."""
    result = await run_shell(
        config,
        command,
        cwd,
        run_shell_command_timeout(config, timeout_s),
        max_output_bytes,
        env,
    )
    return RunShellCommandOutput(**result.model_dump())


async def _spawn_exec_process(
    config: ExecutorConfig,
    argv: list[str],
    cwd: str,
    env: dict[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """Start one direct executable without routing through the configured shell."""
    child_env = _subprocess_env(config)
    child_env.update(env or {})
    process_group = new_process_group_kwargs()
    command = _shell_join_argv(argv)
    try:
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=child_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **process_group,
        )
    except FileNotFoundError as exc:
        raise process_start_not_found_error(
            exc,
            executable=str(argv[0]),
            command=command,
            cwd=cwd,
        ) from exc


async def _run_exec(
    config: ExecutorConfig,
    argv: list[str],
    *,
    cwd: str = ".",
    timeout_s: int | None = None,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Run one trusted argv under explicit executor-owned policy."""
    if not argv:
        raise ValueError("argv must not be empty")
    command = _shell_join_argv(argv)
    resolved_cwd = resolve_path(
        cwd,
        base=resolve_default_workdir(config.default_workdir),
        must_exist=True,
    )
    start = time.time()
    audit("run_shell_command_start", command=command, cwd=str(resolved_cwd))
    timeout = clamp_timeout(config, timeout_s)
    proc: asyncio.subprocess.Process | None = None
    timed_out = False
    termination_error = ""
    output_limit = _effective_output_limit(config)
    stdout_tail = TailBuffer(output_limit, bytearray())
    stderr_tail = TailBuffer(output_limit, bytearray())
    reader_tasks: list[asyncio.Task[None]] = []

    async def spawn_and_wait() -> None:
        nonlocal proc
        proc, cancelled = await _await_process_start(
            _spawn_exec_process(config, argv, str(resolved_cwd), env)
        )
        # A child may have produced output before its handle was registered.
        # Start draining both pipes even if registration outlasted the deadline.
        if proc is not None:
            reader_tasks.extend(
                [
                    asyncio.create_task(
                        _read_stream_tail(proc.stdout, stdout_tail)
                    ),
                    asyncio.create_task(
                        _read_stream_tail(proc.stderr, stderr_tail)
                    ),
                ]
            )
        if cancelled:
            raise asyncio.CancelledError
        assert proc is not None
        await proc.wait()

    semaphore = _command_semaphore(config)
    acquired = False
    try:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
            acquired = True
            elapsed = max(0.0, time.time() - start)
            await asyncio.wait_for(
                spawn_and_wait(), timeout=max(0.001, timeout - elapsed)
            )
        except TimeoutError:
            timed_out = True
            if proc is None:
                reader_tasks = []
                termination_error = "Timed out while starting subprocess"
            else:
                termination_error = await _terminate_bounded_process(proc)
        except asyncio.CancelledError:
            if proc is not None:
                await asyncio.shield(_terminate_bounded_process(proc))
            raise
    finally:
        if acquired:
            semaphore.release()

    if reader_tasks:
        await _finish_reader_tasks(reader_tasks)
    if termination_error:
        stderr_tail.append(termination_error.encode())
    stdout_b, stderr_b, total_truncated = _shared_tail_bytes(
        bytes(stdout_tail.data), bytes(stderr_tail.data), output_limit
    )
    duration_ms = int((time.time() - start) * 1000)
    result = CommandResult(
        ok=(proc is not None and proc.returncode == 0 and not timed_out),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        cwd=display_path(
            resolved_cwd, resolve_default_workdir(config.default_workdir)
        ),
        command=command,
        stdout=stdout_b.decode(errors="replace"),
        stderr=stderr_b.decode(errors="replace"),
        truncated=(
            stdout_tail.truncated or stderr_tail.truncated or total_truncated
        ),
    )
    audit(
        "run_shell_command_end",
        command=command,
        cwd=str(resolved_cwd),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        truncated=result.truncated,
    )
    return result


def _tmux_session_cwd(args: list[str]) -> str:
    """Return the new-session cwd used to resolve a relative configured shell."""
    if args and args[0] == "new-session":
        try:
            return args[args.index("-c") + 1]
        except ValueError, IndexError:
            pass
    return "."


def _resolved_tmux_shell(config: ExecutorConfig, session_cwd: str = ".") -> str:
    """Resolve the configured persistent shell without trusting account $SHELL."""
    configured = os.path.expanduser(_effective_shell_executable(config))
    candidate = shutil.which(
        configured, path=_subprocess_env(config).get("PATH")
    )
    if candidate:
        return candidate
    if os.path.isabs(configured):
        return configured
    return os.path.abspath(os.path.join(session_cwd, configured))


def _tmux_session_name(name: str | None = None) -> str:
    """Normalize user-facing shell names into the tmux naming scheme used by the server."""
    base = name or f"mcp-{uuid.uuid4().hex[:8]}"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", base.strip())[:64].strip(".-")
    return cleaned or f"mcp-{uuid.uuid4().hex[:8]}"


async def tmux(
    config: ExecutorConfig, args: list[str], timeout_s: int = 10
) -> CommandResult:
    """Run tmux directly with a resolved configured shell in its environment."""
    selection = require_tmux(config.tmux_bin)
    if selection.path is None:  # pragma: no cover - require_tmux enforces this.
        raise RuntimeError("tmux executable resolution returned no path")
    return await _run_exec(
        config,
        [selection.path, *args],
        cwd=".",
        timeout_s=timeout_s,
        env={
            **tmux_env_overrides(),
            "SHELL": _resolved_tmux_shell(config, _tmux_session_cwd(args)),
        },
    )


def _tmux_server_absent(result: CommandResult) -> bool:
    """Return whether tmux conclusively reported that no server is running."""
    detail = f"{result.stderr}\n{result.stdout}".lower()
    return (
        "no server running" in detail
        or "failed to connect to server" in detail
        or (
            "error connecting to " in detail
            and "no such file or directory" in detail
        )
    )


def _persistent_shell_ids(output: Any) -> set[str]:
    """Extract shell ids from native models and compatibility-shim dictionaries."""
    data = output.model_dump() if hasattr(output, "model_dump") else output
    if isinstance(data, dict):
        items = data.get("shells", data.get("sessions", []))
    else:
        items = getattr(output, "shells", getattr(output, "sessions", []))
    shell_ids: set[str] = set()
    for item in items:
        value = (
            item.get("shell_id") or item.get("session_id")
            if isinstance(item, dict)
            else getattr(item, "shell_id", None)
            or getattr(item, "session_id", None)
        )
        if value:
            shell_ids.add(str(value))
    return shell_ids


async def _cleanup_failed_tmux_start(
    config: ExecutorConfig, shell_id: str
) -> None:
    """Kill a newly created tmux session despite creator cancellation."""
    cleanup = asyncio.create_task(
        tmux(config, ["kill-session", "-t", f"={shell_id}"], timeout_s=5)
    )
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            continue
    result = cleanup.result()
    if not result.ok and not _tmux_server_absent(result):
        raise RuntimeError(
            result.stderr
            or result.stdout
            or f"failed to clean up persistent shell {shell_id}"
        )


async def _start_persistent_shell_locked(
    config: ExecutorConfig,
    store: ToolSessionStore,
    cwd: str = ".",
    name: str | None = None,
    command: str | None = None,
    *,
    owner_session_id: str | None = None,
    shell_id: str | None = None,
    forbidden_shell_ids: frozenset[str] = frozenset(),
) -> StartPersistentShellOutput:
    """Start a persistent shell while the creation lock is held."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        shell_id = shell_id or _tmux_session_name(name)
        if shell_id in forbidden_shell_ids:
            raise ValueError(f"Persistent shell id is reserved: {shell_id}")
        resolved_cwd = resolve_path(
            cwd,
            base=resolve_default_workdir(config.default_workdir),
            must_exist=True,
        )
        return await conpty.start(
            config,
            store,
            shell_id,
            str(resolved_cwd),
            command,
            owner_session_id,
            _subprocess_env(config),
        )
    shell_id = shell_id or _tmux_session_name(name)
    if shell_id in forbidden_shell_ids:
        raise ValueError(
            f"persistent shell id {shell_id!r} is reserved by a tracked job"
        )
    resolved_cwd = resolve_path(
        cwd,
        base=resolve_default_workdir(config.default_workdir),
        must_exist=True,
    )
    active_shell_ids = await authoritative_persistent_shell_ids_execute(
        config, store
    )
    if active_shell_ids is None:
        raise RuntimeError(
            "Persistent shell inventory is unavailable; refusing to start a new "
            "session until the backend can report active shells authoritatively."
        )
    if shell_id in active_shell_ids:
        raise RuntimeError(
            f"Persistent shell id already exists: {shell_id}. Choose a different "
            "name or stop the existing shell first."
        )
    max_sessions = max(1, config.max_tmux_sessions)
    if len(active_shell_ids) >= max_sessions:
        active = ", ".join(sorted(active_shell_ids))
        raise RuntimeError(
            f"Refusing to start more than {max_sessions} persistent shell "
            f"sessions; active shell ids: {active or '<unknown>'}. Use "
            "list_persistent_shells and kill_persistent_shell to release capacity."
        )
    configured_shell = _resolved_tmux_shell(config, str(resolved_cwd))
    if (
        shutil.which(configured_shell, path=_subprocess_env(config).get("PATH"))
        is None
    ):
        raise ShellExecutableNotFoundError(
            configured_shell,
            command or configured_shell,
            resolved_cwd,
            "configured shell executable was not found or is not executable",
        )
    initial = command or configured_shell
    cmd = [
        "new-session",
        "-d",
        "-s",
        shell_id,
        "-c",
        str(resolved_cwd),
    ]
    if command is not None:
        cmd.append(command)
    if owner_session_id is not None:
        cmd.extend(
            [
                ";",
                "set-option",
                "-t",
                shell_id,
                _TMUX_OWNER_OPTION,
                owner_session_id,
            ]
        )
    try:
        result = await tmux(config, cmd)
        if not result.ok:
            raise RuntimeError(result.stderr or result.stdout)
        if command is None:
            alive = await tmux(
                config, ["has-session", "-t", f"={shell_id}"], timeout_s=5
            )
            if not alive.ok:
                detail = (alive.stderr or alive.stdout).strip()
                message = f"Persistent shell session exited during startup: {shell_id}"
                if detail:
                    message += f" ({detail})"
                raise RuntimeError(message)
        audit(
            "start_persistent_shell",
            shell_id=shell_id,
            cwd=str(resolved_cwd),
            command=initial,
            backend="tmux",
        )
        return StartPersistentShellOutput(
            shell_id=shell_id,
            cwd=str(resolved_cwd),
            command=initial,
            backend="tmux",
        )
    except BaseException:
        try:
            await _cleanup_failed_tmux_start(config, shell_id)
        except Exception as cleanup_error:
            raise PersistentShellCleanupUncertainError(
                f"persistent shell startup failed and cleanup was not confirmed: {shell_id}"
            ) from cleanup_error
        raise


async def start_persistent_shell_execute(
    config: ExecutorConfig,
    store: ToolSessionStore,
    cwd: str = ".",
    name: str | None = None,
    command: str | None = None,
    *,
    owner_session_id: str | None = None,
    forbidden_shell_ids: frozenset[str] = frozenset(),
    preallocated_shell_id: str | None = None,
) -> StartPersistentShellOutput:
    """Start one persistent shell without racing the configured capacity."""
    async with (
        _persistent_shell_creation_lock(),
        _persistent_shell_admission_lock(),
    ):
        if preallocated_shell_id is not None:
            if owner_session_id is None or not is_reserved_shell_id(
                preallocated_shell_id
            ):
                raise ValueError("Invalid private Shell reservation")
            reserved_shell_id = preallocated_shell_id
        else:
            normalized = _tmux_session_name(name)
            if is_reserved_shell_id(normalized):
                raise ValueError(
                    "Shell id belongs to the private Chat namespace"
                )
            reserved_shell_id = (
                normalized if owner_session_id is not None else None
            )
        if (
            reserved_shell_id is not None
            and reserved_shell_id in forbidden_shell_ids
        ):
            raise ValueError(
                f"persistent shell id {reserved_shell_id!r} is reserved by a tracked job"
            )
        session_store = None
        reservation_added = False
        if reserved_shell_id is not None:
            assert owner_session_id is not None
            session_store = store
            reservation_added = session_store.reserve_persistent_shell(
                owner_session_id,
                reserved_shell_id,
                exclusive=True,
            )
            if preallocated_shell_id is not None and not reservation_added:
                raise ValueError("Private Shell identity is already reserved")
        try:
            token = _PERSISTENT_SHELL_PRESERVE_IDS.set(
                frozenset(
                    {reserved_shell_id} if reserved_shell_id is not None else ()
                )
            )
            try:
                return await _start_persistent_shell_locked(
                    config,
                    store,
                    cwd,
                    name,
                    command,
                    owner_session_id=owner_session_id,
                    shell_id=reserved_shell_id,
                    forbidden_shell_ids=forbidden_shell_ids,
                )
            finally:
                _PERSISTENT_SHELL_PRESERVE_IDS.reset(token)
        except PersistentShellCleanupUncertainError:
            # Keep the reservation so pruning and teardown remain fail closed
            # until authoritative backend reconciliation is possible.
            raise
        except BaseException:
            if reserved_shell_id is not None and reservation_added:
                assert owner_session_id is not None
                assert session_store is not None
                try:
                    session_store.release_session_persistent_shell(
                        owner_session_id, reserved_shell_id
                    )
                except Exception as rollback_error:
                    raise RuntimeError(
                        "persistent shell startup failed and durable ownership "
                        "rollback was not confirmed: "
                        f"{reserved_shell_id}"
                    ) from rollback_error
            raise


async def send_persistent_shell_input_execute(
    config: ExecutorConfig,
    shell_id: str,
    input_text: str,
    enter: bool = True,
) -> SendPersistentShellInputOutput:
    """Send input to a persistent shell, optionally appending Enter."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.send(shell_id, input_text, enter)
    if input_text:
        result = await tmux(
            config, ["send-keys", "-l", "-t", shell_id, input_text]
        )
        if not result.ok:
            raise RuntimeError(result.stderr or result.stdout)
    if enter:
        result = await tmux(config, ["send-keys", "-t", shell_id, "Enter"])
        if not result.ok:
            raise RuntimeError(result.stderr or result.stdout)
    audit(
        "send_persistent_shell_input",
        shell_id=shell_id,
        bytes=len(input_text.encode()),
        enter=enter,
        backend="tmux",
    )
    return SendPersistentShellInputOutput(
        shell_id=shell_id,
        sent_bytes=len(input_text.encode()),
        enter=enter,
    )


def _validate_persistent_shell_size(cols: int, rows: int) -> tuple[int, int]:
    columns = int(cols)
    lines = int(rows)
    if (
        not PERSISTENT_SHELL_MIN_COLUMNS
        <= columns
        <= PERSISTENT_SHELL_MAX_COLUMNS
    ):
        raise ValueError(
            f"cols must be between {PERSISTENT_SHELL_MIN_COLUMNS} and "
            f"{PERSISTENT_SHELL_MAX_COLUMNS}"
        )
    if not PERSISTENT_SHELL_MIN_ROWS <= lines <= PERSISTENT_SHELL_MAX_ROWS:
        raise ValueError(
            f"rows must be between {PERSISTENT_SHELL_MIN_ROWS} and "
            f"{PERSISTENT_SHELL_MAX_ROWS}"
        )
    return columns, lines


async def resize_persistent_shell_execute(
    config: ExecutorConfig, shell_id: str, cols: int, rows: int
) -> ResizePersistentShellOutput:
    """Resize one persistent terminal when supported by its backend."""
    columns, lines = _validate_persistent_shell_size(cols, rows)
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.resize(shell_id, columns, lines)
    result = await tmux(
        config,
        [
            "resize-window",
            "-t",
            shell_id,
            "-x",
            str(columns),
            "-y",
            str(lines),
        ],
    )
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout)
    audit(
        "resize_persistent_shell",
        shell_id=shell_id,
        cols=columns,
        rows=lines,
        backend="tmux",
    )
    return ResizePersistentShellOutput(
        shell_id=shell_id,
        cols=columns,
        rows=lines,
        resized=True,
        backend="tmux",
    )


async def read_persistent_shell_output_execute(
    config: ExecutorConfig,
    shell_id: str,
    lines: int = 200,
    *,
    preserve_ansi: bool = False,
) -> ReadPersistentShellOutput:
    """Read recent output from a persistent shell."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.read(shell_id, lines, preserve_ansi)
    capture_args = ["capture-pane", "-p"]
    if preserve_ansi:
        capture_args.append("-e")
    capture_args.extend(["-t", shell_id, "-S", f"-{max(1, lines)}"])
    result = await tmux(config, capture_args)
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout)
    audit(
        "read_persistent_shell_output",
        shell_id=shell_id,
        lines=lines,
        preserve_ansi=preserve_ansi,
        backend="tmux",
    )
    return ReadPersistentShellOutput(
        shell_id=shell_id,
        output=result.stdout,
        lines=lines,
        backend="tmux",
    )


async def kill_persistent_shell_execute(
    config: ExecutorConfig,
    store: ToolSessionStore,
    shell_id: str,
) -> KillPersistentShellOutput:
    """Terminate a persistent shell by its normalized shell id."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.kill(store, shell_id)
    result = await tmux(config, ["kill-session", "-t", shell_id])
    audit(
        "kill_persistent_shell",
        shell_id=shell_id,
        ok=result.ok,
        backend="tmux",
    )
    output = KillPersistentShellOutput(
        shell_id=shell_id,
        killed=result.ok,
        stderr=result.stderr,
        backend="tmux",
    )
    if output.killed:
        store.release_persistent_shell(shell_id)
    return output


async def list_owned_persistent_shell_ids_execute(
    config: ExecutorConfig,
    store: ToolSessionStore,
    owner_session_id: str,
) -> list[str] | None:
    """Return owned shell ids, or None when discovery is non-authoritative."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.owned(owner_session_id)
    selection = resolve_tmux(config.tmux_bin)
    if selection.path is None and selection.source == "unavailable":
        # A session that has never durably reserved a shell has nothing to
        # clean up even when the tmux backend itself is unavailable. Keep
        # fail-closed behavior for any session with durable shell ownership.
        try:
            session = store.require_session(owner_session_id)
        except Exception:
            return None
        return [] if not session.persistent_shell_ids else None
    result = await tmux(
        config,
        [
            "list-sessions",
            "-F",
            f"#{{session_name}}\t#{{{_TMUX_OWNER_OPTION}}}",
        ],
        timeout_s=5,
    )
    if not result.ok:
        return [] if _tmux_server_absent(result) else None
    owned: list[str] = []
    for line in result.stdout.splitlines():
        shell_id, _, owner = line.partition("\t")
        if shell_id and owner == owner_session_id:
            owned.append(shell_id)
    return owned


async def _persistent_shell_inventory_execute(
    config: ExecutorConfig,
    store: ToolSessionStore,
    *,
    preserve_shell_ids: set[str] | None = None,
) -> tuple[ListPersistentShellsOutput, bool]:
    """Return the shell inventory and whether an empty result is authoritative."""
    if host_os() is HostOS.WINDOWS:
        from ..terminal import conpty

        return await conpty.inventory(store, preserve_shell_ids)
    selection = resolve_tmux(config.tmux_bin)
    if selection.path is None and selection.source == "unavailable":
        return ListPersistentShellsOutput(shells=[]), False
    result = await tmux(
        config,
        [
            "list-sessions",
            "-F",
            "#{session_name}\t#{session_created}\t#{session_attached}",
        ],
        timeout_s=5,
    )
    if not result.ok:
        if _tmux_server_absent(result):
            store.reconcile_persistent_shells(set(preserve_shell_ids or ()))
            return ListPersistentShellsOutput(shells=[]), True
        return ListPersistentShellsOutput(shells=[]), False
    shells = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if parts:
            shells.append(
                {
                    "shell_id": parts[0],
                    "created": parts[1] if len(parts) > 1 else None,
                    "attached": parts[2] if len(parts) > 2 else None,
                    "backend": "tmux",
                }
            )
    output = ListPersistentShellsOutput(shells=shells)
    store.reconcile_persistent_shells(
        _persistent_shell_ids(output) | set(preserve_shell_ids or ())
    )
    return output, True


async def _authoritative_persistent_shell_ids_locked(
    config: ExecutorConfig,
    store: ToolSessionStore,
    *,
    preserve_shell_ids: set[str] | None = None,
) -> set[str] | None:
    """Return live shell ids while the backend admission lock is held."""
    try:
        output, authoritative = await _persistent_shell_inventory_execute(
            config,
            store,
            preserve_shell_ids=preserve_shell_ids,
        )
    except Exception:
        return None
    if not authoritative:
        return None
    return _persistent_shell_ids(output)


async def authoritative_persistent_shell_ids_execute(
    config: ExecutorConfig, store: ToolSessionStore
) -> set[str] | None:
    """Return live shell ids, or None when the backend inventory is uncertain."""
    async with _persistent_shell_admission_lock():
        preserve_shell_ids = (
            set(_PERSISTENT_SHELL_PRESERVE_IDS.get())
            if _PERSISTENT_SHELL_ADMISSION_OWNER.get() is asyncio.current_task()
            else set()
        )
        return await _authoritative_persistent_shell_ids_locked(
            config,
            store,
            preserve_shell_ids=preserve_shell_ids,
        )


async def list_persistent_shells_execute(
    config: ExecutorConfig, store: ToolSessionStore
) -> ListPersistentShellsOutput:
    """List active persistent shells managed by this executor."""
    async with _persistent_shell_admission_lock():
        output, _authoritative = await _persistent_shell_inventory_execute(
            config, store
        )
        return output
