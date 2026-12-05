"""Minimal shell dialect differences; process containment is separate (#385)."""

import shlex
import subprocess
import sys
from pathlib import PureWindowsPath

from .host import HostOS, host_os


def default_shell() -> str:
    return "powershell.exe" if host_os() is HostOS.WINDOWS else "/bin/bash"


def default_python() -> str:
    if host_os() is not HostOS.WINDOWS:
        return "python3"
    return sys.executable


def _windows_shell(shell: str) -> str:
    name = PureWindowsPath(shell).name.lower()
    if name in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
        return "powershell"
    if name in {"cmd", "cmd.exe"}:
        return "cmd"
    raise ValueError(f"unsupported Windows shell dialect: {shell}")


def interactive_shell_argv(shell: str) -> list[str]:
    """Start only supported interactive Windows ConPTY shell dialects."""
    if _windows_shell(shell) != "powershell":
        raise ValueError("interactive ConPTY requires PowerShell or pwsh")
    return [shell, "-NoLogo", "-NoProfile"]


def shell_argv(
    shell: str, command: str, *, login: bool = False, system: str | None = None
) -> list[str]:
    """Build argv without invoking another shell to quote a command."""
    if host_os(system) is HostOS.WINDOWS:
        if _windows_shell(shell) == "cmd":
            # cmd inherits the OEM code page; Executor pipes are UTF-8.
            return [shell, "/D", "/S", "/C", "chcp 65001 >NUL & " + command]
        # PowerShell -Command otherwise folds native child exit codes to 1.
        check_exit = (
            "; if (-not $?) { "
            "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 "
            "}"
        )
        # Windows PowerShell 5.1 pipes use the system code page by default.
        # WorkGate decodes command output as UTF-8 on every platform.
        utf8_output = (
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        )
        return [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            utf8_output + command + check_exit,
        ]
    return [shell, "-lc" if login else "-c", command]


def windows_shell_command(shell: str, command: str) -> str | list[str]:
    """Return a raw cmd.exe command line or standard argv for PowerShell.

    Python's subprocess.list2cmdline escapes embedded double quotes with
    backslashes, which cmd.exe /D /S /C does not unescape. Passing a
    pre-quoted raw command line preserves quoted paths and arguments verbatim.
    """
    argv = shell_argv(shell, command, system="Windows")
    if _windows_shell(shell) == "cmd":
        tail = argv[-1]
        if any(char in tail for char in ("\r", "\n", "\x00")):
            raise ValueError(
                "cmd.exe commands cannot contain newlines or NUL bytes"
            )
        prefix = subprocess.list2cmdline(argv[:-1])
        return f'{prefix} "{tail}"'
    return argv


def shell_join_argv(
    argv: list[str], *, shell: str, system: str | None = None
) -> str:
    """Quote Python script invocation in the configured shell dialect."""
    if host_os(system) is HostOS.WINDOWS:
        if _windows_shell(shell) != "powershell":
            raise ValueError("Python script quoting for cmd.exe is unsupported")
        return "& " + " ".join(
            "'" + arg.replace("'", "''") + "'" for arg in argv
        )
    return shlex.join(argv)


def shell_env_prefix(
    shell: str,
    command: str,
    overrides: dict[str, str],
    *,
    system: str | None = None,
) -> str:
    """Compose already-validated environment assignments for a shell command."""
    if not overrides:
        return command
    if host_os(system) is HostOS.WINDOWS:
        if _windows_shell(shell) != "powershell":
            raise ValueError(
                "environment overrides for cmd.exe are unsupported"
            )
        assignments = []
        for name, value in overrides.items():
            escaped = value.replace("'", "''")
            assignments.append(f"$env:{name} = '{escaped}'")
        return "; ".join([*assignments, command])
    assignments = [
        f"{name}={shlex.quote(value)}" for name, value in overrides.items()
    ]
    return f"{' '.join(assignments)} {command}"
