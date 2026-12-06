import pytest

from workgate_control.control.runtime import build_control_runtime
from workgate_control.control.transfers.session_copy import (
    SESSION_COPY_MANAGED_KIND,
)
from workgate_control.oauth.core.state import (
    OAuthState,
    oauth_state,
    use_oauth_state,
)
from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import Settings
from workgate_core.jobs.managed import (
    ManagedJobsRuntime,
    managed_jobs_runtime,
    use_managed_jobs_runtime,
)
from workgate_core.persistence import (
    FileStateStore,
    get_state_store,
    use_state_store,
)
from workgate_executor.executor.runtime import build_executor_runtime
from workgate_executor.executor.services import build_runtime_services


def _outer_services(tmp_path):
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=tmp_path / "outer-state",
    )
    return settings, FileStateStore(lambda: settings.state_dir)


def test_executor_runtime_services_construct_explicit_store_dependencies(
    tmp_path,
):
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=tmp_path / ".state",
    )
    services = build_runtime_services(resolve_executor_config(settings))

    assert services.state_store.layout.root == settings.state_dir
    with use_state_store(services.state_store):
        assert get_state_store() is services.state_store


def test_role_runtime_construction_does_not_rebind_state_context(tmp_path):
    outer_settings, outer_state_store = _outer_services(tmp_path)
    with use_state_store(outer_state_store):
        control = build_control_runtime(
            Settings(
                default_workdir=tmp_path / "unused-control-workspace",
                state_dir=tmp_path / "control-state",
                auth_mode="none",
            )
        )
        executor = build_runtime_services(
            resolve_executor_config(
                Settings(
                    default_workdir=tmp_path,
                    state_dir=tmp_path / "executor-state",
                )
            )
        )

        assert control.state_store is not outer_state_store
        assert not hasattr(control, "tool_session_store")
        assert executor.state_store is not outer_state_store
        assert executor.tool_session_store is not None
        assert get_state_store() is outer_state_store
        assert outer_settings.state_dir == outer_state_store.layout.root


@pytest.mark.asyncio
async def test_control_runtime_lifespan_does_not_rebind_state_context(tmp_path):
    _, outer_state_store = _outer_services(tmp_path)
    runtime = build_control_runtime(
        Settings(
            default_workdir=tmp_path / "control-must-not-use-workspace",
            state_dir=tmp_path / "control-state",
            auth_mode="none",
        )
    )
    with use_state_store(outer_state_store):
        async with runtime.lifespan() as active:
            assert active is runtime
            assert get_state_store() is outer_state_store
        assert get_state_store() is outer_state_store
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        await runtime.start()


@pytest.mark.asyncio
async def test_executor_runtime_lifespan_does_not_rebind_state_context(
    tmp_path,
):
    _, outer_state_store = _outer_services(tmp_path)
    runtime = build_executor_runtime(
        resolve_executor_config(
            Settings(
                default_workdir=tmp_path,
                state_dir=tmp_path / "executor-state",
            )
        ),
        enable_control_connection=False,
    )
    with use_state_store(outer_state_store):
        with pytest.raises(RuntimeError, match="boom"):
            async with runtime.lifespan():
                assert get_state_store() is outer_state_store
                raise RuntimeError("boom")
        assert get_state_store() is outer_state_store


@pytest.mark.asyncio
async def test_executor_terminal_start_failure_preserves_state_context(
    tmp_path, monkeypatch
):
    _, outer_state_store = _outer_services(tmp_path)
    runtime = build_executor_runtime(
        resolve_executor_config(
            Settings(
                default_workdir=tmp_path,
                state_dir=tmp_path / "executor-state",
            )
        ),
        enable_control_connection=False,
    )

    async def fail_terminal_start() -> None:
        raise RuntimeError("terminal start failed")

    monkeypatch.setattr(runtime.terminal_runtime, "start", fail_terminal_start)
    with use_state_store(outer_state_store):
        with pytest.raises(RuntimeError, match="terminal start failed"):
            await runtime.start()
        assert get_state_store() is outer_state_store
        assert runtime._closed is True
    await runtime.aclose()


@pytest.mark.asyncio
async def test_control_runtime_does_not_rebind_oauth_or_managed_jobs_context(
    tmp_path,
) -> None:
    outer_oauth = OAuthState(tmp_path / "outer-oauth-state")
    outer_jobs = ManagedJobsRuntime()
    await outer_jobs.start()
    runtime = build_control_runtime(
        Settings(
            default_workdir=tmp_path / "unused-control-workspace",
            state_dir=tmp_path / "control-state",
            auth_mode="none",
        )
    )
    assert runtime.managed_jobs_runtime.role_config is runtime.config
    try:
        with use_oauth_state(outer_oauth), use_managed_jobs_runtime(outer_jobs):
            assert oauth_state() is outer_oauth
            assert managed_jobs_runtime() is outer_jobs
            async with runtime.lifespan():
                assert oauth_state() is outer_oauth
                assert managed_jobs_runtime() is outer_jobs
                assert (
                    SESSION_COPY_MANAGED_KIND
                    in runtime.managed_jobs_runtime.handlers
                )
            assert oauth_state() is outer_oauth
            assert managed_jobs_runtime() is outer_jobs
    finally:
        await runtime.aclose()
        await outer_jobs.aclose()


@pytest.mark.asyncio
async def test_control_human_ui_start_failure_rolls_back_control_dependencies(
    tmp_path, monkeypatch
) -> None:
    _, outer_state_store = _outer_services(tmp_path)
    outer_oauth = OAuthState(tmp_path / "outer-oauth-state")
    runtime = build_control_runtime(
        Settings(
            default_workdir=tmp_path / "unused-control-workspace",
            state_dir=tmp_path / "control-state",
            auth_mode="none",
        )
    )

    async def fail_ui_start() -> None:
        raise RuntimeError("WebUI start failed")

    monkeypatch.setattr(runtime.human_ui_runtime, "start", fail_ui_start)
    try:
        with use_state_store(outer_state_store), use_oauth_state(outer_oauth):
            with pytest.raises(RuntimeError, match="WebUI start failed"):
                await runtime.start()
            assert get_state_store() is outer_state_store
            assert oauth_state() is outer_oauth
        assert runtime.oauth_state._closed is True
        assert runtime._closed is True
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_control_runtime_close_can_retry_failed_owned_cleanup(
    tmp_path,
) -> None:
    runtime = build_control_runtime(
        Settings(
            default_workdir=tmp_path / "unused-control-workspace",
            state_dir=tmp_path / "control-state",
            auth_mode="none",
        )
    )
    await runtime.start()
    original_close = runtime.managed_jobs_runtime.aclose
    calls = 0

    async def fail_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("close failed once")
        await original_close()

    runtime.managed_jobs_runtime.aclose = fail_once  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="close failed once"):
        await runtime.aclose()
    await runtime.aclose()
    assert calls == 2
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        await runtime.start()


@pytest.mark.asyncio
async def test_executor_runtime_close_can_retry_failed_owned_cleanup(
    tmp_path,
) -> None:
    runtime = build_executor_runtime(
        resolve_executor_config(
            Settings(
                default_workdir=tmp_path,
                state_dir=tmp_path / "executor-state",
            )
        ),
        enable_control_connection=False,
    )
    await runtime.start()
    original_close = runtime.terminal_runtime.aclose
    calls = 0

    async def fail_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("close failed once")
        await original_close()

    runtime.terminal_runtime.aclose = fail_once  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="close failed once"):
        await runtime.aclose()
    await runtime.aclose()
    assert calls == 2
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        await runtime.start()


@pytest.mark.asyncio
async def test_control_idle_sweep_starts_and_stops_with_runtime(tmp_path):
    runtime = build_control_runtime(
        Settings(
            state_dir=tmp_path / "idle-control",
            auth_mode="none",
            task_idle_block_after_s=86400,
        )
    )
    async with runtime.lifespan():
        assert runtime._idle_sweep_task is not None
        assert not runtime._idle_sweep_task.done()
    assert runtime._idle_sweep_task is None

    disabled = build_control_runtime(
        Settings(
            state_dir=tmp_path / "disabled-control",
            auth_mode="none",
            task_idle_block_after_s=0,
            agent_session_retention_s=0,
        )
    )
    async with disabled.lifespan():
        assert disabled._idle_sweep_task is None


@pytest.mark.asyncio
async def test_retention_uses_existing_control_maintenance_loop(
    tmp_path, monkeypatch
):
    import asyncio

    runtime = build_control_runtime(
        Settings(
            auth_mode="none",
            state_dir=tmp_path / "retention-only",
            task_idle_block_after_s=0,
            agent_session_retention_s=100,
        )
    )
    called = asyncio.Event()

    async def reaper():
        called.set()

    monkeypatch.setattr(
        runtime.session_coordinator, "reap_expired_sessions", reaper
    )
    async with runtime.lifespan():
        assert runtime._idle_sweep_task is not None
        await asyncio.wait_for(called.wait(), timeout=3)
    assert runtime._idle_sweep_task is None


@pytest.mark.asyncio
async def test_shutdown_waits_for_in_flight_session_retention_cleanup(
    tmp_path, monkeypatch
):
    import asyncio

    runtime = build_control_runtime(
        Settings(
            auth_mode="none",
            state_dir=tmp_path / "retention-shutdown",
            task_idle_block_after_s=0,
            agent_session_retention_s=10,
        )
    )
    entered = asyncio.Event()
    released = asyncio.Event()
    finished = asyncio.Event()

    async def reaper():
        entered.set()
        await released.wait()
        finished.set()

    monkeypatch.setattr(
        runtime.session_coordinator, "reap_expired_sessions", reaper
    )
    await runtime.start()
    await asyncio.wait_for(entered.wait(), timeout=3)
    closing = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    assert not closing.done()
    released.set()
    await asyncio.wait_for(closing, timeout=3)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_maintenance_runs_opted_in_task_sweep_and_session_retention(
    tmp_path, monkeypatch
):
    import asyncio

    runtime = build_control_runtime(
        Settings(
            auth_mode="none",
            state_dir=tmp_path / "combined-maintenance",
            task_idle_block_after_s=86400,
            agent_session_retention_s=86400,
        )
    )
    task_called = asyncio.Event()
    session_called = asyncio.Event()

    async def task_sweep():
        task_called.set()

    async def session_sweep():
        session_called.set()

    monkeypatch.setattr(runtime.task_service, "sweep_idle_tasks", task_sweep)
    monkeypatch.setattr(
        runtime.session_coordinator, "reap_expired_sessions", session_sweep
    )
    async with runtime.lifespan():
        await asyncio.wait_for(task_called.wait(), timeout=3)
        await asyncio.wait_for(session_called.wait(), timeout=3)


@pytest.mark.asyncio
async def test_shutdown_waits_for_in_flight_opted_in_task_sweep(
    tmp_path, monkeypatch
):
    import asyncio

    runtime = build_control_runtime(
        Settings(
            auth_mode="none",
            state_dir=tmp_path / "task-sweep-shutdown",
            task_idle_block_after_s=86400,
            agent_session_retention_s=0,
        )
    )
    entered = asyncio.Event()
    released = asyncio.Event()
    finished = asyncio.Event()

    async def task_sweep():
        entered.set()
        await released.wait()
        finished.set()

    monkeypatch.setattr(runtime.task_service, "sweep_idle_tasks", task_sweep)
    await runtime.start()
    await asyncio.wait_for(entered.wait(), timeout=3)
    closing = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    assert not closing.done()
    released.set()
    await asyncio.wait_for(closing, timeout=3)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_control_shutdown_drains_generation_drivers_before_native_services(
    tmp_path, monkeypatch
):
    import asyncio

    from workgate_chat.hosted_chat.control_plugin import HostedChatControlPlugin
    from workgate_chat.hosted_chat.plugin_state import generation_supervisor

    runtime = build_control_runtime(
        Settings(
            default_workdir=tmp_path,
            state_dir=tmp_path / "generation-shutdown",
            auth_mode="none",
        ),
        plugins=(HostedChatControlPlugin(),),
    )
    started = asyncio.Event()
    stopped = asyncio.Event()
    original = runtime.managed_jobs_runtime.aclose

    async def driver():
        started.set()
        try:
            await asyncio.Event().wait()
            return True
        finally:
            stopped.set()

    async def close_native():
        assert stopped.is_set()
        await original()

    monkeypatch.setattr(runtime.managed_jobs_runtime, "aclose", close_native)
    async with runtime.lifespan():
        assert generation_supervisor(runtime).start("local-user", "run", driver)
        await started.wait()
    assert stopped.is_set()
    assert not generation_supervisor(runtime).active("local-user", "run")
