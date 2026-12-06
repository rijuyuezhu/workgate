"""Executor-owned runtime and capability orientation for execution sessions."""

import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from workgate_core.config.executor import ExecutorConfig
from workgate_core.platform.posix.tmux import resolve_tmux
from workgate_core.platform.process import run_bounded_capture
from workgate_core.platform.terminal import supports_raw_terminal_host
from workgate_core.version import __version__, package_version
from workgate_protocol.schemas.result_models.session import (
    SessionCapabilitiesEnvironment,
    SessionEnvironment,
    SessionLimits,
    SessionRuntimeEnvironment,
    SessionToolProbe,
    SessionToolsEnvironment,
)

from ..browser import browser_capability_available
from ..gui import gui_capability_available

_PROBE_TIMEOUT_S = 1.5
_POWERSHELL_PROBE_TIMEOUT_S = 10.0
_CMD_SHELL_NAMES = frozenset({"cmd", "cmd.exe"})
_WINDOWS_POWERSHELL_NAMES = frozenset({"powershell", "powershell.exe"})
_ALL_POWERSHELL_NAMES = frozenset(
    {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
)
_CACHE_TTL_S = 5.0
_VERSION_RE = re.compile(
    r"(?<![0-9])([0-9]+(?:\.[0-9]+){1,3}(?:[-+._]?[A-Za-z0-9]+)*)"
)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._+-]+")
_CACHE_LOCK = threading.Lock()
_TOOL_CACHE: dict[
    tuple[object, ...], tuple[float, SessionToolsEnvironment]
] = {}


@dataclass(frozen=True)
class _CommandProbe:
    name: str
    command: tuple[str, ...] | None
    source: str | None


def _safe_token(value: str, fallback: str, maximum: int = 80) -> str:
    normalized = _SAFE_TOKEN_RE.sub("_", value.strip())[:maximum].strip("_")
    return normalized or fallback


def _normalized_os(system: str) -> str:
    lowered = system.strip().lower()
    if lowered == "darwin":
        return "macos"
    return _safe_token(lowered, "unknown")


def _program_name(executable: str) -> str:
    return executable.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _strip_windows_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _resolve_command(value: str) -> tuple[str, ...] | None:
    stripped = value.strip()
    if not stripped:
        return None
    direct = Path(_strip_windows_quotes(stripped)).expanduser()
    if direct.is_file():
        return (str(direct),)
    try:
        parts = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not parts:
        return None
    if os.name == "nt":
        parts = [_strip_windows_quotes(part) for part in parts]
    executable = parts[0]
    path = Path(executable).expanduser()
    resolved = str(path) if path.is_file() else shutil.which(executable)
    if not resolved:
        return None
    return (resolved, *parts[1:])


def _version_command(command: tuple[str, ...], kind: str) -> tuple[str, ...]:
    if kind == "tmux":
        return (*command, "-V")
    if kind == "shell":
        name = _program_name(command[0])
        if name in _CMD_SHELL_NAMES:
            return (*command, "/c", "ver")
        if name in _WINDOWS_POWERSHELL_NAMES:
            return (
                *command,
                "-NoLogo",
                "-NoProfile",
                "-Command",
                "$PSVersionTable.PSVersion.ToString()",
            )
    return (*command, "--version")


def _probe_timeout_s(command: tuple[str, ...], kind: str) -> float:
    if kind == "shell" and _program_name(command[0]) in _ALL_POWERSHELL_NAMES:
        return _POWERSHELL_PROBE_TIMEOUT_S
    return _PROBE_TIMEOUT_S


def _extract_version(output: str) -> str | None:
    match = _VERSION_RE.search(output[:4096])
    return match.group(1)[:80] if match else None


def _probe_command(spec: _CommandProbe) -> SessionToolProbe:
    if spec.command is None:
        return SessionToolProbe(
            available=False,
            status="missing",
            source=spec.source,
        )
    try:
        returncode, output = run_bounded_capture(
            list(_version_command(spec.command, spec.name)),
            timeout=_probe_timeout_s(spec.command, spec.name),
            include_stderr=True,
        )
    except subprocess.TimeoutExpired:
        return SessionToolProbe(
            available=False,
            status="timeout",
            source=spec.source,
        )
    except OSError:
        return SessionToolProbe(
            available=False,
            status="error",
            source=spec.source,
        )
    return SessionToolProbe(
        available=returncode == 0,
        status="available" if returncode == 0 else "error",
        version=_extract_version(output),
        source=spec.source,
    )


def _tool_probe_context(
    config: ExecutorConfig,
) -> tuple[tuple[object, ...], tuple[_CommandProbe, ...]]:
    tmux = resolve_tmux(config.tmux_bin)
    probes = (
        _CommandProbe(
            "shell", _resolve_command(config.shell_executable), "configured"
        ),
        _CommandProbe("git", _resolve_command(config.git_bin), "configured"),
        _CommandProbe("ripgrep", _resolve_command(config.rg_bin), "configured"),
        _CommandProbe(
            "tmux",
            (tmux.path,) if tmux.path else None,
            tmux.source,
        ),
    )
    key: tuple[object, ...] = (
        os.name,
        *(probe.command for probe in probes),
        *(probe.source for probe in probes),
    )
    return key, probes


def _collect_tools(config: ExecutorConfig) -> SessionToolsEnvironment:
    key, probes = _tool_probe_context(config)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _TOOL_CACHE.get(key)
        if cached is not None and now - cached[0] <= _CACHE_TTL_S:
            return cached[1].model_copy(deep=True)

    results: dict[str, SessionToolProbe] = {}
    with ThreadPoolExecutor(max_workers=len(probes)) as executor:
        futures = {
            executor.submit(_probe_command, probe): probe.name
            for probe in probes
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                results[name] = future.result()
            except Exception:
                results[name] = SessionToolProbe(
                    available=False,
                    status="error",
                )

    tools = SessionToolsEnvironment(
        shell=results["shell"],
        git=results["git"],
        ripgrep=results["ripgrep"],
        tmux=results["tmux"],
    )
    with _CACHE_LOCK:
        _TOOL_CACHE.clear()
        _TOOL_CACHE[key] = (now, tools.model_copy(deep=True))
    return tools


def _runtime_environment() -> SessionRuntimeEnvironment:
    return SessionRuntimeEnvironment(
        workgate_version=__version__,
        package_version=package_version(),
        python_implementation=_safe_token(
            platform.python_implementation(), "unknown"
        ),
        python_version=platform.python_version()[:80],
        runtime_kind="frozen" if getattr(sys, "frozen", False) else "source",
        os=_normalized_os(platform.system()),
        release=_safe_token(platform.release(), "unknown"),
        architecture=_safe_token(platform.machine(), "unknown"),
        process_bits=64 if struct.calcsize("P") * 8 >= 64 else 32,
    )


def _limits(config: ExecutorConfig) -> SessionLimits:
    return SessionLimits(
        shell_default_timeout_s=config.run_shell_default_timeout_s,
        shell_max_timeout_s=config.run_shell_max_timeout_s,
        max_output_bytes=config.max_output_bytes,
        max_jobs=config.max_jobs,
        max_job_log_bytes=config.max_job_log_bytes,
        max_session_snapshots=config.max_session_snapshots,
        max_session_snapshot_bytes=config.max_session_snapshot_bytes,
        max_file_read_bytes=config.max_file_read_bytes,
        max_file_write_bytes=config.max_file_write_bytes,
        max_view_image_bytes=config.max_view_image_bytes,
        max_search_results=config.max_grep_results,
        max_glob_results=config.max_glob_results,
        max_tree_entries=config.max_tree_entries,
        max_directory_entries=config.max_directory_entries,
        max_concurrent_commands=config.max_concurrent_commands,
        max_persistent_shells=config.max_tmux_sessions,
        max_transfer_archive_entries=config.max_transfer_archive_entries,
        max_transfer_unpacked_bytes=config.max_transfer_unpacked_bytes,
    )


def collect_executor_session_environment(
    config: ExecutorConfig,
) -> SessionEnvironment:
    """Collect bounded orientation from executor-owned config and machine state."""
    try:
        tools = _collect_tools(config)
    except Exception:
        unavailable = SessionToolProbe(available=False, status="error")
        tools = SessionToolsEnvironment(
            shell=unavailable,
            git=unavailable,
            ripgrep=unavailable,
            tmux=unavailable,
        )
    return SessionEnvironment(
        runtime=_runtime_environment(),
        tools=tools,
        capabilities=SessionCapabilitiesEnvironment(
            raw_pty=supports_raw_terminal_host() and tools.tmux.available,
            browser=browser_capability_available(),
            gui=gui_capability_available(),
        ),
        limits=_limits(config),
    )
