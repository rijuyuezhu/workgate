from pathlib import Path

import workgate_executor.executor.hello as hello_ops
from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import Settings
from workgate_executor.executor.hello import build_executor_hello
from workgate_protocol.protocol.executor import (
    EXECUTOR_CAPABILITY_BROWSER,
    EXECUTOR_CAPABILITY_GUI,
    EXECUTOR_CAPABILITY_SESSIONS,
    JobInventorySummary,
    SessionInventorySummary,
    ShellInventorySummary,
)


def test_executor_hello_reports_complete_current_v1_namespace(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        hello_ops, "browser_capability_available", lambda: False
    )
    monkeypatch.setattr(hello_ops, "gui_capability_available", lambda: False)
    config = resolve_executor_config(Settings(default_workdir=tmp_path))

    hello = hello_ops.build_executor_hello(config)

    assert hello.runtime.workgate_version
    assert hello.default_workdir == str(tmp_path.resolve(strict=False))
    assert hello.capabilities == (EXECUTOR_CAPABILITY_SESSIONS,)
    assert hello.sessions == ()
    assert hello.shells == ()
    assert hello.jobs == ()


def test_executor_hello_carries_supplied_resource_inventory(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        hello_ops, "browser_capability_available", lambda: False
    )
    monkeypatch.setattr(hello_ops, "gui_capability_available", lambda: False)
    config = resolve_executor_config(Settings(default_workdir=tmp_path))
    session_id = "sess_0000000000000000000001"
    sessions = (
        SessionInventorySummary(
            session_id=session_id,
            workdir=str(tmp_path),
            has_persistent_shells=True,
            has_active_jobs=True,
        ),
    )
    shells = (ShellInventorySummary(shell_id="shell-1", session_id=session_id),)
    jobs = (
        JobInventorySummary(
            job_id="job-1", session_id=session_id, status="running"
        ),
    )

    hello = build_executor_hello(
        config, sessions=sessions, shells=shells, jobs=jobs
    )

    assert hello.sessions == sessions
    assert hello.shells == shells
    assert hello.jobs == jobs


def test_executor_hello_advertises_browser_only_when_usable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(hello_ops, "browser_capability_available", lambda: True)
    monkeypatch.setattr(hello_ops, "gui_capability_available", lambda: False)
    config = resolve_executor_config(Settings(default_workdir=tmp_path))

    hello = hello_ops.build_executor_hello(config)

    assert hello.capabilities == (
        EXECUTOR_CAPABILITY_SESSIONS,
        EXECUTOR_CAPABILITY_BROWSER,
    )


def test_executor_hello_advertises_gui_only_when_usable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        hello_ops, "browser_capability_available", lambda: False
    )
    monkeypatch.setattr(hello_ops, "gui_capability_available", lambda: True)
    config = resolve_executor_config(Settings(default_workdir=tmp_path))

    hello = hello_ops.build_executor_hello(config)

    assert hello.capabilities == (
        EXECUTOR_CAPABILITY_SESSIONS,
        EXECUTOR_CAPABILITY_GUI,
    )


def test_executor_hello_builder_does_not_import_resource_authorities() -> None:
    source = Path(
        "packages/workgate-executor/src/workgate_executor/executor/hello.py"
    ).read_text(encoding="utf-8")

    assert "tool_session" not in source
    assert "remote_worker" not in source
    assert "executor.jobs" not in source
    assert "executor.shell" not in source
