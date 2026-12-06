"""Tests for Windows cmd.exe command-tail quoting preservation (R1-4/5/7)."""

import pytest

from workgate_core.platform.shell import windows_shell_command


def test_windows_cmd_preserves_embedded_quotes_without_backslash_escaping():
    cmd = windows_shell_command(
        r"C:\Windows\System32\cmd.exe",
        'echo "hello world" & dir "C:\\Program Files"',
    )
    assert isinstance(cmd, str)
    assert cmd == (
        r"C:\Windows\System32\cmd.exe /D /S /C "
        r'"chcp 65001 >NUL & echo "hello world" & dir "C:\Program Files""'
    )
    assert r"\"" not in cmd


def test_windows_cmd_quotes_shell_path_with_spaces():
    cmd = windows_shell_command(
        r"C:\My Tools\cmd.exe",
        'echo "quoted"',
    )
    assert isinstance(cmd, str)
    assert cmd.startswith(r'"C:\My Tools\cmd.exe" /D /S /C "chcp 65001 >NUL & ')
    assert cmd.endswith('echo "quoted""')


@pytest.mark.parametrize(
    "bad", ["echo hi\nwhoami", "echo hi\rwhoami", "echo \x00"]
)
def test_windows_cmd_rejects_control_characters(bad):
    with pytest.raises(ValueError, match="newlines or NUL"):
        windows_shell_command("cmd.exe", bad)


def test_windows_powershell_keeps_argv_list():
    argv = windows_shell_command("powershell.exe", 'Write-Output "hello"')
    assert isinstance(argv, list)
    assert argv[0] == "powershell.exe"
    assert "-Command" in argv
    assert 'Write-Output "hello"' in argv[-1]
