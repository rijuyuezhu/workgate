import asyncio
import contextlib
import os
import signal
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from tests.support.paired import build_paired_mcp
from tests.support.responses import mcp_structured
from tests.support.responses import (
    python_shell_command as _python_shell_command,
)
from tests.support.sessions import (
    get_test_tool_session_store as get_tool_session_store,
)

import workgate_control.control.mcp.watchdogs as mcp_watchdogs
import workgate_executor.executor.shell.shell as shell_ops
from workgate_control.control.http.app import build_http_app
from workgate_control.control.tool_timeouts import tool_timeout_s
from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import clear_settings_cache, get_settings
from workgate_executor.executor.shell.shell import (
    _shared_tail_bytes,
    _subprocess_env,
    _tmux_session_name,
    clamp_timeout,
    read_persistent_shell_output_execute,
    resize_persistent_shell_execute,
    run_shell,
    run_shell_command_timeout,
    send_persistent_shell_input_execute,
)
from workgate_protocol.schemas.result_models.shell import CommandResult

# Test-only providers preserve legacy regression injection points while the
# production executor module remains free of ambient Settings/store globals.
_shell_ops_test_hooks = cast(Any, shell_ops)
_shell_ops_test_hooks.get_settings = get_settings
_shell_ops_test_hooks.get_tool_session_store = get_tool_session_store


def _executor_config(**overrides):
    provider = getattr(shell_ops, "get_settings", get_settings)
    config = resolve_executor_config(provider())
    return replace(config, **overrides) if overrides else config


def _executor_store():
    provider = getattr(
        shell_ops, "get_tool_session_store", get_tool_session_store
    )
    return provider()


def test_bounded_runner_uses_trusted_absolute_script():
    argv = shell_ops._bounded_runner_argv("/bin/sh", "echo hi")

    assert argv[0] == sys.executable
    assert os.path.isabs(argv[1])
    assert argv[1].endswith(
        os.path.join(
            "workgate_executor", "executor", "shell", "bounded_runner.py"
        )
    )
    assert "-m" not in argv


def test_windows_bounded_runner_uses_startup_gate(monkeypatch):
    from workgate_core.platform.host import HostOS

    monkeypatch.setattr(shell_ops, "host_os", lambda: HostOS.WINDOWS)
    argv = shell_ops._bounded_runner_argv("powershell.exe", "Write-Output 42")
    assert "--shell" in argv and "powershell.exe" in argv
    assert "--command" in argv and "Write-Output 42" in argv
    assert "bounded_runner.py" in argv[1]


def test_persistent_shell_ids_accepts_models_and_compatibility_dicts():
    assert shell_ops._persistent_shell_ids(
        SimpleNamespace(
            shells=[
                SimpleNamespace(shell_id="model-shell"),
                {"shell_id": "dict-shell"},
                {"session_id": "legacy-shell"},
            ]
        )
    ) == {"model-shell", "dict-shell", "legacy-shell"}


@pytest.mark.asyncio
async def test_persistent_shell_creation_is_serialized(monkeypatch):
    monkeypatch.setattr(shell_ops, "_PERSISTENT_SHELL_CREATION_LOCK", None)
    active = 0
    peak = 0

    async def fake_start(
        _config,
        _store,
        cwd=".",
        name=None,
        command=None,
        *,
        owner_session_id=None,
        shell_id=None,
        forbidden_shell_ids=frozenset(),
    ):
        nonlocal active, peak
        assert owner_session_id is None
        assert shell_id is None
        assert forbidden_shell_ids == frozenset()
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return (cwd, name, command)

    monkeypatch.setattr(shell_ops, "_start_persistent_shell_locked", fake_start)

    results = await asyncio.gather(
        shell_ops.start_persistent_shell_execute(
            _executor_config(), _executor_store(), ".", "one", "echo one"
        ),
        shell_ops.start_persistent_shell_execute(
            _executor_config(), _executor_store(), ".", "two", "echo two"
        ),
    )

    assert peak == 1
    assert results == [
        (".", "one", "echo one"),
        (".", "two", "echo two"),
    ]


@pytest.mark.asyncio
async def test_persistent_shell_rejects_job_reserved_id_before_start():
    forbidden = frozenset({"job-shell"})
    with pytest.raises(ValueError, match="reserved by a tracked job"):
        await shell_ops.start_persistent_shell_execute(
            _executor_config(),
            _executor_store(),
            ".",
            "job-shell",
            "echo hidden",
            owner_session_id="sess_0000000000000000000001",
            forbidden_shell_ids=forbidden,
        )
    with pytest.raises(ValueError, match="reserved by a tracked job"):
        await shell_ops.start_persistent_shell_execute(
            _executor_config(),
            _executor_store(),
            ".",
            "job-shell",
            "echo hidden",
            forbidden_shell_ids=forbidden,
        )


@pytest.mark.asyncio
async def test_persistent_shell_admission_reenters_only_in_same_task(
    monkeypatch,
):
    gate = asyncio.Lock()
    events: list[tuple[str, str]] = []
    child_entered = asyncio.Event()

    @contextlib.asynccontextmanager
    async def fake_cross_process_lock(namespace: str, key: str):
        async with gate:
            events.append(("enter", f"{namespace}:{key}"))
            try:
                yield
            finally:
                events.append(("exit", f"{namespace}:{key}"))

    async def child():
        async with shell_ops._persistent_shell_admission_lock():
            child_entered.set()

    monkeypatch.setattr(
        shell_ops, "cross_process_lock", fake_cross_process_lock
    )

    async with (
        shell_ops._persistent_shell_admission_lock(),
        shell_ops._persistent_shell_admission_lock(),
    ):
        task = asyncio.create_task(child())
        await asyncio.sleep(0)
        assert not child_entered.is_set()

    await task
    assert events == [
        ("enter", "persistent-shell-admission:tmux"),
        ("exit", "persistent-shell-admission:tmux"),
        ("enter", "persistent-shell-admission:tmux"),
        ("exit", "persistent-shell-admission:tmux"),
    ]


@pytest.mark.asyncio
async def test_owned_tmux_shell_is_reserved_before_backend_start(monkeypatch):
    events: list[tuple[str, str]] = []

    class FakeStore:
        def reserve_persistent_shell(
            self,
            session_id: str,
            shell_id: str,
            *,
            exclusive: bool = False,
        ):
            assert exclusive is True
            events.append(("reserve", f"{session_id}:{shell_id}"))
            return True

        def release_session_persistent_shell(
            self, session_id: str, shell_id: str
        ) -> None:
            events.append(("release", f"{session_id}:{shell_id}"))

    async def fake_start(
        _config,
        _store,
        cwd=".",
        name=None,
        command=None,
        *,
        owner_session_id=None,
        shell_id=None,
        preserve_shell_ids=None,
        forbidden_shell_ids=frozenset(),
    ):
        assert (cwd, name, command) == (".", "owned", "echo ok")
        assert owner_session_id == "SESSION1"
        assert shell_id == "reserved-shell"
        assert preserve_shell_ids is None
        assert forbidden_shell_ids == frozenset()
        events.append(("start", shell_id))
        return SimpleNamespace(shell_id=shell_id)

    monkeypatch.setattr(
        shell_ops, "_tmux_session_name", lambda _name: "reserved-shell"
    )
    store = FakeStore()
    monkeypatch.setattr(shell_ops, "_start_persistent_shell_locked", fake_start)

    result = await shell_ops.start_persistent_shell_execute(
        _executor_config(),
        cast(Any, store),
        ".",
        "owned",
        "echo ok",
        owner_session_id="SESSION1",
    )

    assert result.shell_id == "reserved-shell"
    assert events == [
        ("reserve", "SESSION1:reserved-shell"),
        ("start", "reserved-shell"),
    ]


@pytest.mark.asyncio
async def test_tmux_reconciliation_preserves_inflight_reservation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / ".state"))
    clear_settings_cache()
    store = get_tool_session_store()
    store.clear()
    session = store.create_session(
        session_id="sess_0000000000000000000001", workdir=tmp_path
    )
    assert store.reserve_persistent_shell(
        session.session_id, "reserved-shell", exclusive=True
    )

    async def fake_tmux(_config, args: list[str], timeout_s: int = 10):
        _ = timeout_s
        assert args[0] == "list-sessions"
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=str(tmp_path),
            command="tmux",
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )
    monkeypatch.setattr(shell_ops, "tmux", fake_tmux)

    token = shell_ops._PERSISTENT_SHELL_PRESERVE_IDS.set(
        frozenset({"reserved-shell"})
    )
    try:
        assert (
            await shell_ops.authoritative_persistent_shell_ids_execute(
                _executor_config(), store
            )
            == set()
        )
    finally:
        shell_ops._PERSISTENT_SHELL_PRESERVE_IDS.reset(token)

    assert store.require_session(session.session_id).persistent_shell_ids == (
        "reserved-shell",
    )
    assert (
        await shell_ops.authoritative_persistent_shell_ids_execute(
            _executor_config(), store
        )
        == set()
    )
    assert store.require_session(session.session_id).persistent_shell_ids == ()


@pytest.mark.asyncio
async def test_owned_tmux_shell_rolls_back_reservation_after_confirmed_failure(
    monkeypatch,
):
    events: list[tuple[str, str]] = []

    class FakeStore:
        def reserve_persistent_shell(
            self,
            session_id: str,
            shell_id: str,
            *,
            exclusive: bool = False,
        ):
            assert exclusive is True
            events.append(("reserve", f"{session_id}:{shell_id}"))
            return True

        def release_session_persistent_shell(
            self, session_id: str, shell_id: str
        ) -> None:
            events.append(("release", f"{session_id}:{shell_id}"))

    async def failing_start(*_args, **_kwargs):
        events.append(("start", "reserved-shell"))
        raise RuntimeError("backend start failed")

    monkeypatch.setattr(
        shell_ops, "_tmux_session_name", lambda _name: "reserved-shell"
    )
    store = FakeStore()
    monkeypatch.setattr(
        shell_ops, "_start_persistent_shell_locked", failing_start
    )

    with pytest.raises(RuntimeError, match="backend start failed"):
        await shell_ops.start_persistent_shell_execute(
            _executor_config(),
            cast(Any, store),
            ".",
            "owned",
            owner_session_id="SESSION1",
        )

    assert events == [
        ("reserve", "SESSION1:reserved-shell"),
        ("start", "reserved-shell"),
        ("release", "SESSION1:reserved-shell"),
    ]


@pytest.mark.asyncio
async def test_owned_tmux_shell_keeps_reservation_when_cleanup_is_uncertain(
    monkeypatch,
):
    events: list[tuple[str, str]] = []

    class FakeStore:
        def reserve_persistent_shell(
            self,
            session_id: str,
            shell_id: str,
            *,
            exclusive: bool = False,
        ):
            assert exclusive is True
            events.append(("reserve", f"{session_id}:{shell_id}"))
            return True

        def release_session_persistent_shell(
            self, session_id: str, shell_id: str
        ) -> None:
            events.append(("release", f"{session_id}:{shell_id}"))

    async def uncertain_start(*_args, **_kwargs):
        events.append(("start", "reserved-shell"))
        raise shell_ops.PersistentShellCleanupUncertainError(
            "cleanup not confirmed"
        )

    monkeypatch.setattr(
        shell_ops, "_tmux_session_name", lambda _name: "reserved-shell"
    )
    store = FakeStore()
    monkeypatch.setattr(
        shell_ops, "_start_persistent_shell_locked", uncertain_start
    )

    with pytest.raises(
        shell_ops.PersistentShellCleanupUncertainError,
        match="cleanup not confirmed",
    ):
        await shell_ops.start_persistent_shell_execute(
            _executor_config(),
            cast(Any, store),
            ".",
            "owned",
            owner_session_id="SESSION1",
        )

    assert events == [
        ("reserve", "SESSION1:reserved-shell"),
        ("start", "reserved-shell"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("reservation_added", [True, False])
async def test_owned_tmux_name_collision_preserves_existing_ownership(
    tmp_path, monkeypatch, reservation_added
):
    events: list[tuple[str, str]] = []

    class FakeStore:
        def reserve_persistent_shell(
            self,
            session_id: str,
            shell_id: str,
            *,
            exclusive: bool = False,
        ):
            assert exclusive is True
            events.append(("reserve", f"{session_id}:{shell_id}"))
            return reservation_added

        def release_session_persistent_shell(
            self, session_id: str, shell_id: str
        ) -> None:
            events.append(("release", f"{session_id}:{shell_id}"))

    async def active_inventory(_config, _store, *, preserve_shell_ids=None):
        assert preserve_shell_ids == {"existing-shell"}
        return {"existing-shell"}

    async def unexpected_tmux(*_args, **_kwargs):
        raise AssertionError("a name collision must not call tmux")

    monkeypatch.setattr(
        shell_ops, "_tmux_session_name", lambda _name: "existing-shell"
    )
    monkeypatch.setattr(
        shell_ops,
        "_authoritative_persistent_shell_ids_locked",
        active_inventory,
    )
    store = FakeStore()
    monkeypatch.setattr(shell_ops, "tmux", unexpected_tmux)

    with pytest.raises(RuntimeError, match="already exists: existing-shell"):
        await shell_ops.start_persistent_shell_execute(
            _executor_config(max_tmux_sessions=8, default_workdir=tmp_path),
            cast(Any, store),
            str(tmp_path),
            "existing",
            owner_session_id="SESSION1",
        )

    expected = [("reserve", "SESSION1:existing-shell")]
    if reservation_added:
        expected.append(("release", "SESSION1:existing-shell"))
    assert events == expected


def test_persistent_shell_capacity_is_shared_across_processes(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / ".state"
    active_path = tmp_path / "active-shells"
    barrier_path = tmp_path / "start-both"
    result_paths = [tmp_path / "result-one", tmp_path / "result-two"]
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(workspace))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(state_dir))
    monkeypatch.setenv("WORKGATE_MAX_TMUX_SESSIONS", "1")
    clear_settings_cache()

    script = r"""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import workgate_executor.executor.shell.shell as shell_ops
from workgate_core.config.settings import clear_settings_cache, get_settings
from workgate_core.config.executor import resolve_executor_config
from workgate_executor.executor.services import build_runtime_services
from workgate_core.persistence import use_state_store

workspace = Path(__import__("sys").argv[1])
active_path = Path(__import__("sys").argv[2])
barrier_path = Path(__import__("sys").argv[3])
result_path = Path(__import__("sys").argv[4])
shell_name = __import__("sys").argv[5]
clear_settings_cache()
config = resolve_executor_config(get_settings())
services = build_runtime_services(config)
store = services.tool_session_store
shell_ops._PERSISTENT_SHELL_CREATION_LOCK = None
shell_ops._tmux_session_name = lambda _name: shell_name
shell_ops._resolved_tmux_shell = lambda _config, _cwd: "/bin/sh"
shell_ops.shutil.which = lambda *_args, **_kwargs: "/bin/sh"

async def inventory(_config, _store, *, preserve_shell_ids=None):
    assert preserve_shell_ids == set()
    if not active_path.exists():
        return set()
    return {
        value
        for value in active_path.read_text(encoding="utf-8").splitlines()
        if value
    }

async def fake_tmux(_config, args, timeout_s=10):
    _ = timeout_s
    if args[0] != "new-session":
        raise AssertionError(f"unexpected tmux call: {args}")
    current = []
    if active_path.exists():
        current = [
            value
            for value in active_path.read_text(encoding="utf-8").splitlines()
            if value
        ]
    current.append(args[args.index("-s") + 1])
    active_path.write_text("\n".join(current) + "\n", encoding="utf-8")
    await asyncio.sleep(0.2)
    return SimpleNamespace(ok=True, stdout="", stderr="")

shell_ops._authoritative_persistent_shell_ids_locked = inventory
shell_ops.tmux = fake_tmux
while not barrier_path.exists():
    time.sleep(0.01)
try:
    with use_state_store(services.state_store):
        output = asyncio.run(
            shell_ops.start_persistent_shell_execute(
                config, store, ".", shell_name, "sleep 1"
            )
        )
except Exception as exc:
    result_path.write_text(f"error:{exc}", encoding="utf-8")
else:
    result_path.write_text(f"ok:{output.shell_id}", encoding="utf-8")
"""
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                str(workspace),
                str(active_path),
                str(barrier_path),
                str(result_path),
                name,
            ],
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for result_path, name in zip(result_paths, ("one", "two"), strict=True)
    ]
    try:
        barrier_path.write_text("start", encoding="utf-8")
        for process in processes:
            assert process.wait(timeout=10) == 0
        results = [path.read_text(encoding="utf-8") for path in result_paths]
        assert sum(result.startswith("ok:") for result in results) == 1
        errors = [result for result in results if result.startswith("error:")]
        assert len(errors) == 1
        assert "Refusing to start more than 1 persistent shell" in errors[0]
        assert len(active_path.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.mark.asyncio
async def test_tmux_start_cancellation_cleans_created_session(
    tmp_path, monkeypatch
):
    owner_tag_started = asyncio.Event()
    block_owner_tag = asyncio.Event()
    calls: list[list[str]] = []

    def result(*, ok: bool = True, stderr: str = "") -> CommandResult:
        return CommandResult(
            ok=ok,
            exit_code=0 if ok else 1,
            timed_out=False,
            duration_ms=1,
            cwd=str(tmp_path),
            command="tmux",
            stdout="",
            stderr=stderr,
        )

    async def empty_inventory(_config, _store):
        return set()

    async def fake_tmux(_config, args: list[str], timeout_s: int = 10):  # noqa: ARG001
        calls.append(args)
        if args[0] == "new-session":
            assert args[-6:] == [
                ";",
                "set-option",
                "-t",
                "owned",
                shell_ops._TMUX_OWNER_OPTION,
                "SESSION1",
            ]
            owner_tag_started.set()
            await block_owner_tag.wait()
            return result()
        if args[0] == "kill-session":
            return result()
        raise AssertionError(f"unexpected tmux call: {args}")

    monkeypatch.setattr(
        shell_ops, "authoritative_persistent_shell_ids_execute", empty_inventory
    )
    monkeypatch.setattr(shell_ops, "_tmux_session_name", lambda _name: "owned")
    monkeypatch.setattr(
        shell_ops, "_resolved_tmux_shell", lambda _config, _cwd: "/bin/sh"
    )
    monkeypatch.setattr(
        shell_ops.shutil, "which", lambda *_args, **_kwargs: "/bin/sh"
    )
    monkeypatch.setattr(shell_ops, "tmux", fake_tmux)

    task = asyncio.create_task(
        shell_ops._start_persistent_shell_locked(
            _executor_config(max_tmux_sessions=8, default_workdir=tmp_path),
            _executor_store(),
            str(tmp_path),
            "owned",
            "sleep 60",
            owner_session_id="SESSION1",
        )
    )
    await owner_tag_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert ["kill-session", "-t", "=owned"] in calls


@pytest.mark.asyncio
async def test_failed_tmux_start_cleanup_must_be_authoritative(
    tmp_path, monkeypatch
):
    async def failed_cleanup(_config, _args: list[str], timeout_s: int = 10):  # noqa: ARG001
        return CommandResult(
            ok=False,
            exit_code=1,
            timed_out=False,
            duration_ms=1,
            cwd=str(tmp_path),
            command="tmux",
            stdout="",
            stderr="permission denied",
        )

    monkeypatch.setattr(shell_ops, "tmux", failed_cleanup)

    with pytest.raises(RuntimeError, match="permission denied"):
        await shell_ops._cleanup_failed_tmux_start(_executor_config(), "owned")


@pytest.mark.parametrize(
    "absent_error",
    [
        "no server running on /tmp/tmux/default",
        "failed to connect to server: No such file or directory",
        (
            "error connecting to /tmp/isolated/tmux-1000/default "
            "(No such file or directory)"
        ),
    ],
)
@pytest.mark.asyncio
async def test_list_persistent_shells_clears_stale_owners_when_server_is_absent(
    absent_error,
    monkeypatch,
):
    reconciled: list[set[str]] = []

    async def fake_tmux(_config, _args, timeout_s=10):  # noqa: ARG001
        return CommandResult(
            ok=False,
            exit_code=1,
            duration_ms=1,
            cwd=".",
            command="tmux list-sessions",
            stderr=absent_error,
        )

    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )
    monkeypatch.setattr(shell_ops, "tmux", fake_tmux)
    monkeypatch.setattr(
        shell_ops,
        "get_tool_session_store",
        lambda: SimpleNamespace(
            reconcile_persistent_shells=lambda shell_ids: reconciled.append(
                shell_ids
            )
        ),
    )

    result = await shell_ops.list_persistent_shells_execute(
        _executor_config(), _executor_store()
    )

    assert result.shells == []
    assert reconciled == [set()]


@pytest.mark.asyncio
async def test_list_persistent_shells_preserves_owners_on_unknown_tmux_failure(
    monkeypatch,
):
    reconciled: list[set[str]] = []

    async def fake_tmux(_config, _args, timeout_s=10):  # noqa: ARG001
        return CommandResult(
            ok=False,
            exit_code=1,
            duration_ms=1,
            cwd=".",
            command="tmux list-sessions",
            stderr="permission denied",
        )

    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )
    monkeypatch.setattr(shell_ops, "tmux", fake_tmux)
    monkeypatch.setattr(
        shell_ops,
        "get_tool_session_store",
        lambda: SimpleNamespace(
            reconcile_persistent_shells=lambda shell_ids: reconciled.append(
                shell_ids
            )
        ),
    )

    result = await shell_ops.list_persistent_shells_execute(
        _executor_config(), _executor_store()
    )

    assert result.shells == []
    assert reconciled == []


@pytest.mark.asyncio
async def test_list_owned_shells_returns_none_on_unknown_tmux_failure(
    monkeypatch,
):
    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )

    async def failed_tmux(_config, _args, timeout_s=10):  # noqa: ARG001
        return CommandResult(
            ok=False,
            exit_code=1,
            duration_ms=1,
            cwd=".",
            command="tmux list-sessions",
            stderr="permission denied",
        )

    monkeypatch.setattr(shell_ops, "tmux", failed_tmux)

    assert (
        await shell_ops.list_owned_persistent_shell_ids_execute(
            _executor_config(), _executor_store(), "SESSION1"
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("durable_shell_ids", "expected"),
    [([], []), (["owned-shell"], None)],
)
async def test_list_owned_shells_handles_unavailable_tmux_from_durable_ownership(
    monkeypatch,
    durable_shell_ids,
    expected,
):
    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(path=None, source="unavailable"),
    )
    monkeypatch.setattr(
        shell_ops,
        "get_tool_session_store",
        lambda: SimpleNamespace(
            require_session=lambda session_id: SimpleNamespace(
                session_id=session_id,
                persistent_shell_ids=list(durable_shell_ids),
            )
        ),
    )

    assert (
        await shell_ops.list_owned_persistent_shell_ids_execute(
            _executor_config(), _executor_store(), "SESSION1"
        )
        == expected
    )


@pytest.mark.asyncio
async def test_list_owned_shells_treats_absent_server_as_authoritative_empty(
    monkeypatch,
):
    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )

    async def absent_tmux(_config, _args, timeout_s=10):  # noqa: ARG001
        return CommandResult(
            ok=False,
            exit_code=1,
            duration_ms=1,
            cwd=".",
            command="tmux list-sessions",
            stderr="error connecting to /tmp/tmux/default (No such file or directory)",
        )

    monkeypatch.setattr(shell_ops, "tmux", absent_tmux)

    assert (
        await shell_ops.list_owned_persistent_shell_ids_execute(
            _executor_config(), _executor_store(), "SESSION1"
        )
        == []
    )


@pytest.mark.asyncio
async def test_list_owned_shells_filters_owner_from_authoritative_inventory(
    monkeypatch,
):
    monkeypatch.setattr(
        shell_ops,
        "resolve_tmux",
        lambda _configured: SimpleNamespace(
            path="/usr/bin/tmux", source="system"
        ),
    )

    async def listed_tmux(_config, _args, timeout_s=10):  # noqa: ARG001
        return CommandResult(
            ok=True,
            exit_code=0,
            duration_ms=1,
            cwd=".",
            command="tmux list-sessions",
            stdout="owned\tSESSION1\nother\tSESSION2\n",
        )

    monkeypatch.setattr(shell_ops, "tmux", listed_tmux)

    assert await shell_ops.list_owned_persistent_shell_ids_execute(
        _executor_config(), _executor_store(), "SESSION1"
    ) == ["owned"]


def test_tmux_session_name_strips_invalid_edges_and_has_safe_fallback():
    assert _tmux_session_name("  ..example shell--  ") == "example-shell"

    fallback = _tmux_session_name("..--")
    assert fallback.startswith("mcp-")
    assert len(fallback) <= 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "payload"),
    [
        ("bash", {"command": "echo ok"}),
        ("run_python_code", {"code": "print('ok')"}),
    ],
)
async def test_bounded_tool_timeout_at_and_above_public_cap(
    tmp_path, monkeypatch, tool, payload
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    mcp, _harness = build_paired_mcp(get_settings())
    session = mcp_structured(
        await mcp.call_tool("session_start", {"workdir": "."})
    )
    cap = get_settings().run_shell_max_timeout_s
    assert cap == 3600
    args = {"session_id": session["session_id"], **payload}
    result = mcp_structured(
        await mcp.call_tool(tool, {**args, "timeout_s": cap})
    )
    assert result["result"]["ok"] is True
    assert "ok" in result["result"]["stdout"]
    with pytest.raises(ToolError, match=f"timeout_s must be <= {cap} seconds"):
        await mcp.call_tool(tool, {**args, "timeout_s": cap + 1})


def test_control_tool_watchdog_ignores_executor_shell_policy(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_TOOL_TIMEOUT_S", "0.01")
    monkeypatch.setenv("WORKGATE_RUN_SHELL_DEFAULT_TIMEOUT_S", "1")
    monkeypatch.setenv("WORKGATE_RUN_SHELL_MAX_TIMEOUT_S", "1")
    clear_settings_cache()

    assert tool_timeout_s("list_files") == 0.01
    assert tool_timeout_s("bash") == 0.01
    assert tool_timeout_s("run_python_code") == 0.01

    monkeypatch.setenv("WORKGATE_RUN_SHELL_MAX_TIMEOUT_S", "120")
    clear_settings_cache()
    assert tool_timeout_s("bash") == 0.01
    # Explicit bounded command timeouts get a shared cleanup margin.
    assert tool_timeout_s("bash", args={"timeout_s": 120}) == 135
    assert tool_timeout_s("run_python_code", args={"timeout_s": 120}) == 135
    for name in ("bash", "run_python_code", "browser_run_script"):
        assert tool_timeout_s(name, args={"timeout_s": 3600}) == 3615
        assert tool_timeout_s(name, args={"timeout_s": 3601}) == 3615
    assert tool_timeout_s("browser_run_script", args={"timeout_s": 120}) == 135
    assert tool_timeout_s("browser_run_script", args={}) == 75
    assert (
        tool_timeout_s("bash", args={"timeout_s": 120, "async_": True}) == 0.01
    )


@pytest.mark.asyncio
async def test_mcp_bounded_python_watchdog_honors_requested_timeout(
    tmp_path, monkeypatch
):
    from workgate_core.config.control import resolve_control_config

    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()
    mcp, _harness = build_paired_mcp(get_settings())
    session = mcp_structured(
        await mcp.call_tool("session_start", {"workdir": "."})
    )
    tiny_control = replace(
        resolve_control_config(get_settings()), tool_timeout_s=0.01
    )
    monkeypatch.setattr(
        mcp_watchdogs,
        "tool_timeout_s",
        lambda name, *, args=None: tool_timeout_s(
            name, config=tiny_control, args=args
        ),
    )
    result = mcp_structured(
        await mcp.call_tool(
            "run_python_code",
            {
                "session_id": session["session_id"],
                "code": "import time; time.sleep(0.1); print('completed')",
                "timeout_s": 10,
            },
        )
    )
    assert result["result"]["ok"] is True
    assert "completed" in result["result"]["stdout"]


@pytest.mark.asyncio
async def test_mcp_shell_timeout_returns_partial_output_after_cleanup(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    mcp, _harness = build_paired_mcp(get_settings())
    session = mcp_structured(
        await mcp.call_tool("session_start", {"workdir": "."})
    )
    monkeypatch.setenv("WORKGATE_TOOL_TIMEOUT_S", "15")
    clear_settings_cache()
    command = _python_shell_command(
        'import sys, time; print("partial-out", flush=True); '
        'print("partial-err", file=sys.stderr, flush=True); time.sleep(10)'
    )

    payload = mcp_structured(
        await mcp.call_tool(
            "bash",
            {
                "session_id": session["session_id"],
                "command": command,
                "timeout_s": 3,
            },
        )
    )
    result = payload["result"]

    assert payload["mode"] == "command"
    assert result["timed_out"] is True
    assert "partial-out" in result["stdout"]
    assert "partial-err" in result["stderr"]


def test_rest_readyz_does_not_expose_default_workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_AUTH_MODE", "none")
    clear_settings_cache()

    response = TestClient(build_http_app()).get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_mcp_tool_watchdog_times_out_sync_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    mcp, harness = build_paired_mcp(get_settings())
    session = mcp_structured(
        await mcp.call_tool("session_start", {"workdir": "."})
    )
    monkeypatch.setattr(mcp_watchdogs, "tool_timeout_s", lambda _name: 0.01)

    original_call = harness.call

    async def blocking_call(executor_id, op, args=None, **kwargs):
        if op == "list_files":
            await asyncio.sleep(0.2)
        return await original_call(executor_id, op, args, **kwargs)

    monkeypatch.setattr(
        harness.control.executor_transport, "call", blocking_call
    )
    with pytest.raises(
        ToolError, match="list_files exceeded 0.01 second tool timeout"
    ):
        await mcp.call_tool(
            "list_files", {"session_id": session["session_id"], "path": "."}
        )


def test_apply_patch_watchdog_covers_both_git_phases(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_TOOL_TIMEOUT_S", "15")
    clear_settings_cache()

    assert tool_timeout_s("apply_patch") == 45
    assert tool_timeout_s("list_files") == 15


def test_run_shell_command_timeout_uses_ten_second_default(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_RUN_SHELL_DEFAULT_TIMEOUT_S", "10")
    clear_settings_cache()

    assert run_shell_command_timeout(_executor_config(), None) == 10


@pytest.mark.asyncio
async def test_spawn_process_resolves_relative_shell_from_command_cwd(
    tmp_path, monkeypatch
):
    config = _executor_config()
    monkeypatch.setattr(shell_ops.os, "name", "posix")
    shell = tmp_path / "bin" / "custom-shell"
    shell.parent.mkdir()
    shell.write_text("#!/bin/sh\n", encoding="utf-8")
    shell.chmod(0o700)
    monkeypatch.setattr(
        shell_ops,
        "_effective_shell_executable",
        lambda _config: "bin/custom-shell",
    )
    monkeypatch.setattr(
        shell_ops.shutil,
        "which",
        lambda command, **_: command,
    )
    calls = []
    sentinel = object()

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return sentinel

    monkeypatch.setattr(shell_ops.asyncio, "create_subprocess_exec", fake_exec)

    result = await shell_ops._spawn_process(config, "echo hi", str(tmp_path))

    assert result is sentinel
    argv = calls[0][0]
    shell_index = argv.index("--shell") + 1
    assert argv[shell_index] == str(shell)
    assert calls[0][1]["cwd"] == str(tmp_path)


def test_run_shell_command_timeout_allows_explicit_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    config = _executor_config()
    assert run_shell_command_timeout(config, None) == 10
    assert run_shell_command_timeout(config, 3600) == 3600

    monkeypatch.setenv("WORKGATE_RUN_SHELL_MAX_TIMEOUT_S", "120")
    clear_settings_cache()
    assert run_shell_command_timeout(_executor_config(), 120) == 120


def test_internal_shell_timeout_uses_at_least_builtin_default(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_RUN_SHELL_DEFAULT_TIMEOUT_S", "5")
    clear_settings_cache()

    assert clamp_timeout(_executor_config(), None) == 60


def test_internal_shell_timeout_uses_larger_run_shell_values(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_RUN_SHELL_DEFAULT_TIMEOUT_S", "120")
    monkeypatch.setenv("WORKGATE_RUN_SHELL_MAX_TIMEOUT_S", "7200")
    clear_settings_cache()

    assert clamp_timeout(_executor_config(), None) == 120
    assert clamp_timeout(_executor_config(), 9999) == 7200


@pytest.mark.asyncio
async def test_trusted_argv_still_rejects_empty_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    with pytest.raises(ValueError, match="argv must not be empty"):
        await shell_ops._run_exec(_executor_config(), [], cwd=str(tmp_path))


@pytest.mark.asyncio
async def test_run_shell_command_timeout_includes_subprocess_spawn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    async def hanging_spawn(
        _config, command: str, cwd: str, env: dict[str, str] | None = None
    ):
        await asyncio.sleep(5)

    monkeypatch.setattr(
        "workgate_executor.executor.shell.shell._spawn_process", hanging_spawn
    )

    result = await run_shell(_executor_config(), "echo never", timeout_s=1)

    assert result.ok is False
    assert result.timed_out is True
    assert result.exit_code is None
    assert "Timed out while starting subprocess" in result.stderr


@pytest.mark.asyncio
async def test_run_shell_does_not_filter_command_text(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(_executor_config(), "echo shutdown", timeout_s=5)

    assert result.ok is True
    assert result.timed_out is False
    assert "shutdown" in result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux subreaper")
@pytest.mark.asyncio
async def test_bounded_command_reaps_same_group_background_child(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        "sleep 60 >/dev/null 2>&1 & echo $!",
        timeout_s=5,
    )
    pid = int(result.stdout.strip())
    try:
        assert result.ok is True
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux subreaper")
@pytest.mark.asyncio
async def test_bounded_command_reaps_descendant_that_escapes_process_group(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        "setsid sleep 60 >/dev/null 2>&1 & echo $!",
        timeout_s=5,
    )
    pid = int(result.stdout.strip())
    try:
        assert result.ok is True
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux subreaper")
@pytest.mark.asyncio
async def test_timed_out_bounded_command_reaps_escaped_descendant(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        "setsid sleep 60 >/dev/null 2>&1 & echo $!; sleep 60",
        timeout_s=1,
    )
    pid = int(result.stdout.strip())
    try:
        assert result.timed_out is True
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.asyncio
async def test_run_shell_command_streams_and_bounds_large_output(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        _python_shell_command('import sys; sys.stdout.write("x" * 200000)'),
        timeout_s=5,
        max_output_bytes=1000,
    )

    assert result.ok is True
    assert result.truncated is True
    assert len(result.stdout.encode()) == 1000
    assert result.stderr == ""


def test_shared_tail_bytes_uses_idle_stream_capacity_and_preserves_tails():
    stdout, stderr, truncated = _shared_tail_bytes(
        b"prefix-" + b"o" * 900,
        b"e" * 300,
        1000,
    )

    assert truncated is True
    assert len(stdout) == 700
    assert len(stderr) == 300
    assert stdout == b"o" * 700
    assert stderr == b"e" * 300


def test_shared_tail_bytes_gives_remaining_capacity_to_stderr():
    stdout, stderr, truncated = _shared_tail_bytes(
        b"o" * 300,
        b"prefix-" + b"e" * 900,
        1000,
    )

    assert truncated is True
    assert stdout == b"o" * 300
    assert stderr == b"e" * 700


def test_tail_buffer_ignores_empty_chunks():
    tail = shell_ops.TailBuffer(keep_bytes=4, data=bytearray(b"ok"))

    tail.append(b"")

    assert tail.data == bytearray(b"ok")
    assert tail.total_bytes == 0


@pytest.mark.asyncio
async def test_run_shell_uses_unused_stderr_budget_for_stdout(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        _python_shell_command('import sys; sys.stdout.write("x" * 1500)'),
        timeout_s=5,
        max_output_bytes=2000,
    )

    assert result.ok is True
    assert result.truncated is False
    assert len(result.stdout.encode()) == 1500
    assert result.stderr == ""


@pytest.mark.asyncio
async def test_run_shell_shares_total_budget_between_streams(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        _python_shell_command(
            'import sys; sys.stdout.write("o" * 900); '
            'sys.stderr.write("e" * 900)'
        ),
        timeout_s=5,
        max_output_bytes=1000,
    )

    assert result.ok is True
    assert result.truncated is True
    assert len(result.stdout.encode()) == 500
    assert len(result.stderr.encode()) == 500
    assert len(result.stdout.encode()) + len(result.stderr.encode()) == 1000


@pytest.mark.asyncio
async def test_run_shell_command_timeout_marks_result_and_cleans_up(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    clear_settings_cache()

    result = await run_shell(_executor_config(), "sleep 30", timeout_s=1)

    assert result.ok is False
    assert result.timed_out is True


@pytest.mark.asyncio
async def test_read_persistent_shell_preserves_ansi_only_when_requested(
    monkeypatch,
):
    calls = []

    async def fake_tmux(_config, args: list[str], timeout_s: int = 10):
        calls.append((args, timeout_s))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=".",
            command="tmux",
            stdout="\x1b[32mready\x1b[0m",
        )

    monkeypatch.setattr(
        "workgate_executor.executor.shell.shell.tmux", fake_tmux
    )

    plain = await read_persistent_shell_output_execute(
        _executor_config(), "shell-1", 40
    )
    colored = await read_persistent_shell_output_execute(
        _executor_config(), "shell-1", 40, preserve_ansi=True
    )

    assert plain.output == "\x1b[32mready\x1b[0m"
    assert colored.output == plain.output
    assert calls == [
        (["capture-pane", "-p", "-t", "shell-1", "-S", "-40"], 10),
        (["capture-pane", "-p", "-e", "-t", "shell-1", "-S", "-40"], 10),
    ]


@pytest.mark.asyncio
async def test_resize_persistent_shell_resizes_tmux_window(monkeypatch):
    calls = []

    async def fake_tmux(_config, args: list[str], timeout_s: int = 10):
        calls.append((args, timeout_s))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=".",
            command="tmux",
        )

    monkeypatch.setattr(
        "workgate_executor.executor.shell.shell.tmux", fake_tmux
    )

    result = await resize_persistent_shell_execute(
        _executor_config(), "shell-1", 180, 42
    )

    assert result.model_dump() == {
        "shell_id": "shell-1",
        "cols": 180,
        "rows": 42,
        "resized": True,
        "backend": "tmux",
    }
    assert calls == [
        (["resize-window", "-t", "shell-1", "-x", "180", "-y", "42"], 10)
    ]


@pytest.mark.asyncio
async def test_resize_persistent_shell_rejects_invalid_dimensions():
    with pytest.raises(ValueError, match="cols must be between"):
        await resize_persistent_shell_execute(
            _executor_config(), "shell-1", 10, 24
        )
    with pytest.raises(ValueError, match="rows must be between"):
        await resize_persistent_shell_execute(
            _executor_config(), "shell-1", 80, 2
        )


@pytest.mark.asyncio
async def test_send_shell_invokes_tmux_promptly(monkeypatch):
    calls = []

    async def fake_tmux(_config, args: list[str], timeout_s: int = 10):
        calls.append((args, timeout_s))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=".",
            command="tmux",
        )

    monkeypatch.setattr(
        "workgate_executor.executor.shell.shell.tmux", fake_tmux
    )

    result = await asyncio.wait_for(
        send_persistent_shell_input_execute(
            _executor_config(), "shell-1", "echo ok", enter=True
        ),
        timeout=1,
    )

    assert result.model_dump() == {
        "shell_id": "shell-1",
        "sent_bytes": 7,
        "enter": True,
    }
    assert calls == [
        (["send-keys", "-l", "-t", "shell-1", "echo ok"], 10),
        (["send-keys", "-t", "shell-1", "Enter"], 10),
    ]


@pytest.mark.asyncio
async def test_run_shell_command_filters_server_environment(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_AUTH_MODE", "none")
    monkeypatch.setenv("WORKGATE_OAUTH_ADMIN_PIN", "should-not-leak")
    monkeypatch.setenv("PYTHONPATH", "/app/src")
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", "should-not-leak")
    clear_settings_cache()

    result = await run_shell(
        _executor_config(),
        _python_shell_command(
            "import os; "
            "blocked = ('PYTHONPATH',); "
            "keys = [key for key in sorted(os.environ) "
            "if key in blocked or key.startswith('WORKGATE_') "
            "or key.startswith('DOCKER_')]; "
            "print('\\n'.join(f'{key}={os.environ[key]}' for key in keys), end='')"
        ),
        cwd=str(tmp_path),
    )

    assert result.ok
    assert result.stdout == ""


def test_frozen_subprocess_env_restores_loader_environment(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/bundled")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/bundled/libpreload.so")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/tmp/bundled")
    monkeypatch.setenv("DYLD_LIBRARY_PATH_ORIG", "/opt/homebrew/lib")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/bundled/libinject.dylib")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/bundled", raising=False)
    clear_settings_cache()

    env = _subprocess_env(_executor_config())

    assert env["LD_LIBRARY_PATH"] == "/usr/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env
    assert "LD_PRELOAD" not in env
    assert env["DYLD_LIBRARY_PATH"] == "/opt/homebrew/lib"
    assert "DYLD_LIBRARY_PATH_ORIG" not in env
    assert "DYLD_INSERT_LIBRARIES" not in env


@pytest.mark.asyncio
async def test_frozen_bounded_runner_preserves_bundled_loader_path(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/bundled")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/bundled", raising=False)
    seen = {}

    async def fake_spawn(*argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs["env"]
        return object()

    monkeypatch.setattr(shell_ops.asyncio, "create_subprocess_exec", fake_spawn)
    await shell_ops._spawn_process(_executor_config(), "pwd", str(tmp_path))
    assert seen["argv"][0] == sys.executable
    assert seen["argv"][1].endswith("bounded_runner.py")
    assert seen["env"]["LD_LIBRARY_PATH"] == "/tmp/bundled"
    assert seen["env"]["LD_LIBRARY_PATH_ORIG"] == "/usr/lib"
    assert _subprocess_env(_executor_config())["LD_LIBRARY_PATH"] == "/usr/lib"


def test_non_frozen_subprocess_env_preserves_loader_environment(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/custom/lib")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/original/lib")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    clear_settings_cache()

    env = _subprocess_env(_executor_config())

    assert env["LD_LIBRARY_PATH"] == "/custom/lib"
    assert env["LD_LIBRARY_PATH_ORIG"] == "/original/lib"


@pytest.mark.asyncio
async def test_run_shell_command_applies_configured_environment_filters(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("EXACT_SECRET", "hidden")
    monkeypatch.setenv("PRIVATE_TOKEN", "hidden")
    monkeypatch.setenv("KEEP_VISIBLE", "visible")
    config = _executor_config(
        default_workdir=tmp_path,
        subprocess_env_blocklist=("EXACT_SECRET",),
        subprocess_env_blocked_prefixes=("PRIVATE_",),
    )

    result = await run_shell(
        config,
        _python_shell_command(
            "import os; "
            "print('|'.join(os.environ.get(name, '<missing>') for name in "
            "('EXACT_SECRET', 'PRIVATE_TOKEN', 'KEEP_VISIBLE')))"
        ),
        cwd=str(tmp_path),
    )

    assert result.ok
    assert result.stdout.strip() == "<missing>|<missing>|visible"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["PYTHONPATH", "EXACT_SECRET", "PRIVATE_TOKEN"]
)
async def test_run_shell_command_rejects_blocked_environment_overrides(
    name, tmp_path
):
    config = _executor_config(
        default_workdir=tmp_path,
        subprocess_env_blocklist=("EXACT_SECRET",),
        subprocess_env_blocked_prefixes=("PRIVATE_",),
    )

    with pytest.raises(ValueError, match="blocked by executor policy"):
        await run_shell(
            config,
            "echo unreachable",
            cwd=str(tmp_path),
            env={name: "override"},
        )


def test_configured_filter_wins_after_frozen_loader_restore(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/bundled")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/bundled", raising=False)
    config = _executor_config(
        default_workdir=tmp_path,
        subprocess_env_blocklist=("LD_LIBRARY_PATH",),
    )

    env = _subprocess_env(config)

    assert "LD_LIBRARY_PATH" not in env
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_posix_shell_command_environment_overrides_are_quoted_and_validated():
    config = _executor_config()
    assert (
        shell_ops._command_with_env(
            config, "echo ok", {"SPECIAL_VALUE": "a b'c"}
        )
        == "SPECIAL_VALUE='a b'\"'\"'c' echo ok"
    )
    with pytest.raises(ValueError, match="Invalid environment variable name"):
        shell_ops._command_with_env(config, "echo ok", {"bad-name": "value"})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shell", "exec"])
async def test_timeout_drains_output_from_late_registered_process(
    tmp_path, monkeypatch, mode
):
    from types import SimpleNamespace

    from workgate_executor.executor.shell import shell as shell_module

    config = _executor_config(
        default_workdir=tmp_path,
        state_dir=tmp_path / ".state",
    )
    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    stdout.feed_data(b"partial-out")
    stderr.feed_data(b"partial-err")
    process = SimpleNamespace(
        stdout=stdout, stderr=stderr, stdin=None, returncode=None
    )

    async def spawn(*args, **kwargs):
        return process

    async def late_registration(awaitable):
        proc = await awaitable
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return proc, True

    async def terminate(proc):
        assert proc is process
        proc.returncode = -15
        stdout.feed_eof()
        stderr.feed_eof()
        return ""

    monkeypatch.setattr(shell_module, "_spawn_process", spawn)
    monkeypatch.setattr(shell_module, "_spawn_exec_process", spawn)
    monkeypatch.setattr(shell_module, "_await_process_start", late_registration)
    monkeypatch.setattr(shell_module, "_terminate_bounded_process", terminate)

    if mode == "shell":
        result = await shell_module.run_shell(
            config, "echo unused", cwd=str(tmp_path), timeout_s=1
        )
    else:
        result = await shell_module._run_exec(
            config, ["unused"], cwd=str(tmp_path), timeout_s=1
        )
    assert result.timed_out is True
    assert result.exit_code == -15
    assert result.stdout == "partial-out"
    assert result.stderr == "partial-err"
