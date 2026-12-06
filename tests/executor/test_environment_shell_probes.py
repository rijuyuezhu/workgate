"""Tests for shell-aware Executor environment probes and Windows path resolution."""

import subprocess
from pathlib import Path

import pytest

from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import Settings
from workgate_executor.executor.shell import environment


def test_version_command_is_shell_aware() -> None:
    assert environment._version_command(
        (r"C:\Windows\System32\cmd.exe",), "shell"
    ) == (r"C:\Windows\System32\cmd.exe", "/c", "ver")
    assert environment._version_command(
        (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",),
        "shell",
    ) == (
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-Command",
        "$PSVersionTable.PSVersion.ToString()",
    )
    assert environment._version_command(
        (r"C:\Program Files\PowerShell\7\pwsh.exe",), "shell"
    ) == (r"C:\Program Files\PowerShell\7\pwsh.exe", "--version")
    assert environment._version_command(("/bin/bash",), "shell") == (
        "/bin/bash",
        "--version",
    )
    assert environment._version_command(("/usr/bin/tmux",), "tmux") == (
        "/usr/bin/tmux",
        "-V",
    )


def test_powershell_probe_uses_extended_timeout() -> None:
    assert (
        environment._probe_timeout_s((r"C:\Windows\powershell.exe",), "shell")
        == environment._POWERSHELL_PROBE_TIMEOUT_S
    )
    assert (
        environment._probe_timeout_s(("pwsh.exe",), "shell")
        == environment._POWERSHELL_PROBE_TIMEOUT_S
    )
    assert (
        environment._probe_timeout_s((r"C:\Windows\cmd.exe",), "shell")
        == environment._PROBE_TIMEOUT_S
    )
    assert (
        environment._probe_timeout_s(("/bin/bash",), "shell")
        == environment._PROBE_TIMEOUT_S
    )


def test_resolve_command_handles_spaced_and_quoted_paths(
    tmp_path: Path,
) -> None:
    spaced_dir = tmp_path / "Program Files" / "Git" / "bin"
    spaced_dir.mkdir(parents=True)
    exe = spaced_dir / "git.exe"
    exe.write_text("", encoding="utf-8")

    assert environment._resolve_command(str(exe)) == (str(exe),)
    assert environment._resolve_command(f'"{exe}"') == (str(exe),)
    assert environment._resolve_command("   ") is None


def test_collect_tools_reports_partial_probe_failures_and_windows_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment._TOOL_CACHE.clear()
    shell_exe = tmp_path / "cmd.exe"
    git_exe = tmp_path / "git.exe"
    rg_exe = tmp_path / "rg.exe"
    for path in (shell_exe, git_exe, rg_exe):
        path.write_text("", encoding="utf-8")

    seen: list[tuple[list[str], float]] = []

    def fake_capture(
        argv: list[str],
        *,
        timeout: float,
        include_stderr: bool = False,
    ) -> tuple[int, str]:
        del include_stderr
        seen.append((argv, timeout))
        if argv[0] == str(shell_exe):
            return 0, "Microsoft Windows [Version 10.0.22631.4317]\n"
        if argv[0] == str(git_exe):
            return 1, "git failed"
        if argv[0] == str(rg_exe):
            raise subprocess.TimeoutExpired(argv, timeout)
        return 0, "tmux 3.4"

    monkeypatch.setattr(environment, "run_bounded_capture", fake_capture)
    config = resolve_executor_config(
        Settings(
            shell_executable=str(shell_exe),
            git_bin=str(git_exe),
            rg_bin=str(rg_exe),
            tmux_bin="",
            default_workdir=tmp_path,
            state_dir=tmp_path / "state",
        )
    )
    tools = environment._collect_tools(config)

    assert tools.shell.available is True
    assert tools.shell.status == "available"
    assert tools.shell.version == "10.0.22631.4317"
    assert tools.git.available is False
    assert tools.git.status == "error"
    assert tools.ripgrep.available is False
    assert tools.ripgrep.status == "timeout"
    assert any(argv == [str(shell_exe), "/c", "ver"] for argv, _timeout in seen)
