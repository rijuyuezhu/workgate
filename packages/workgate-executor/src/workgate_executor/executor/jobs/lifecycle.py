"""Shell-attempt materialization and durable job-status reconciliation."""

import re
import sys
from pathlib import Path

from workgate_core.config.executor import ExecutorConfig
from workgate_core.jobs import status as job_status
from workgate_core.jobs.persistence import attempt_paths as _attempt_paths
from workgate_core.jobs.state import JobAttemptPaths, MutableJobRow
from workgate_core.platform.shell import shell_join_argv
from workgate_core.utils.private_files import atomic_write_private_text

_adopt_pending_retry = job_status._adopt_pending_retry
_clear_pending_retry = job_status._clear_pending_retry
_read_status = job_status._read_status
_read_status_path = job_status._read_status_path
_observed_active_operation = job_status._observed_active_operation


def _refresh_job_status(
    job: MutableJobRow,
    active_shells: set[str] | None,
    now: float | None = None,
    *,
    managed_job_has_local_task: job_status.ManagedJobStateProbe,
    managed_job_liveness: job_status.ManagedJobLivenessProbe,
    read_status: job_status.JobStatusReader = _read_status,
    read_status_path: job_status.JobStatusPathReader = _read_status_path,
) -> MutableJobRow:
    """Compatibility seam over process-neutral status reconciliation."""
    return job_status._refresh_job_status(
        job,
        active_shells,
        now,
        managed_job_has_local_task=managed_job_has_local_task,
        managed_job_liveness=managed_job_liveness,
        read_status=read_status,
        read_status_path=read_status_path,
        observed_active_operation=_observed_active_operation,
    )


def _shell_safe_name(value: str) -> str:
    """Return a stable persistent-shell name derived from a job name."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", value.strip())[:48].strip(".-")
    return cleaned or "job"


def _runner_argv(
    config: ExecutorConfig, paths: JobAttemptPaths, cwd: Path
) -> list[str]:
    """Build the internal durable runner invocation for one executor attempt."""
    arguments = [
        "--command-file",
        str(paths["command"]),
        "--log-file",
        str(paths["log"]),
        "--status-file",
        str(paths["status"]),
        "--cwd",
        str(cwd),
        "--shell",
        config.shell_executable,
        "--max-log-bytes",
        str(max(1, config.max_job_log_bytes)),
    ]
    for name in config.subprocess_env_blocklist:
        arguments.extend(["--blocked-env-name", name])
    for prefix in config.subprocess_env_blocked_prefixes:
        arguments.extend(["--blocked-env-prefix", prefix])
    python = sys.executable
    # PowerShell inside ConPTY does not wait for windowless pythonw.exe.
    if sys.platform == "win32" and Path(python).name.lower() == "pythonw.exe":
        python = str(Path(python).with_name("python.exe"))
    return [
        python,
        str(Path(__file__).resolve().with_name("runner_bootstrap.py")),
        *arguments,
    ]


def _prepare_attempt(
    config: ExecutorConfig,
    job_id: str,
    attempt: int,
    command: str,
    cwd: Path,
) -> tuple[JobAttemptPaths, str]:
    """Validate and materialize one executor-owned durable shell attempt."""
    paths = _attempt_paths(job_id, attempt)
    runner_command = shell_join_argv(
        _runner_argv(config, paths, cwd), shell=config.shell_executable
    )
    paths["log"].unlink(missing_ok=True)
    paths["status"].unlink(missing_ok=True)
    paths["status"].with_suffix(".runner-error.json").unlink(missing_ok=True)
    atomic_write_private_text(paths["command"], command)
    return paths, runner_command
