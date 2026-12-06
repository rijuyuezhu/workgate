"""Regression tests for Windows PYTHONHOME isolation in user_subprocess_env (R1-3/#507)."""

import sys

from workgate_core.platform.host import HostOS
from workgate_core.utils import processes


def test_windows_venv_strips_executor_base_pythonhome(monkeypatch):
    monkeypatch.setattr(processes, "host_os", lambda: HostOS.WINDOWS)
    monkeypatch.setattr(sys, "prefix", r"C:\Workgate\.venv")
    monkeypatch.setattr(sys, "base_prefix", r"C:\Python314")
    monkeypatch.setenv("PYTHONHOME", "c:\\python314\\")
    monkeypatch.setenv("KEEP_ME", "ok")

    env = processes.user_subprocess_env(frozen=False)
    assert "PYTHONHOME" not in env
    assert env["KEEP_ME"] == "ok"


def test_windows_venv_preserves_unrelated_pythonhome(monkeypatch):
    monkeypatch.setattr(processes, "host_os", lambda: HostOS.WINDOWS)
    monkeypatch.setattr(sys, "prefix", r"C:\Workgate\.venv")
    monkeypatch.setattr(sys, "base_prefix", r"C:\Python314")
    monkeypatch.setenv("PYTHONHOME", r"C:\OtherPython312")

    env = processes.user_subprocess_env(frozen=False)
    assert env["PYTHONHOME"] == r"C:\OtherPython312"


def test_windows_non_venv_preserves_pythonhome(monkeypatch):
    monkeypatch.setattr(processes, "host_os", lambda: HostOS.WINDOWS)
    monkeypatch.setattr(sys, "prefix", r"C:\Python314")
    monkeypatch.setattr(sys, "base_prefix", r"C:\Python314")
    monkeypatch.setenv("PYTHONHOME", r"C:\Python314")

    env = processes.user_subprocess_env(frozen=False)
    assert env["PYTHONHOME"] == r"C:\Python314"


def test_posix_preserves_pythonhome(monkeypatch):
    monkeypatch.setattr(processes, "host_os", lambda: HostOS.LINUX)
    monkeypatch.setattr(sys, "prefix", "/opt/workgate/.venv")
    monkeypatch.setattr(sys, "base_prefix", "/usr/lib/python3.14")
    monkeypatch.setenv("PYTHONHOME", "/usr/lib/python3.14")

    env = processes.user_subprocess_env(frozen=False)
    assert env["PYTHONHOME"] == "/usr/lib/python3.14"
