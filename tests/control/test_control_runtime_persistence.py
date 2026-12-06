import asyncio
import shutil
from pathlib import Path

import pytest

from workgate_control.control.executor_transport import (
    ExecutorTransportClosedError,
)
from workgate_control.control.runtime import build_control_runtime
from workgate_control.control.state import (
    ControlSessionRecord,
    ExecutorTrustRecord,
)
from workgate_control.oauth.core.client_store import persist_approved_clients
from workgate_control.oauth.core.models import AuthCode, OAuthClient
from workgate_control.oauth.core.security import oauth_signing_secret
from workgate_core.config.control import resolve_control_config
from workgate_core.config.settings import Settings
from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.executor import (
    ExecutorHelloRequest,
    ExecutorResult,
    ExecutorRuntimeSummary,
    JobInventorySummary,
    SessionInventorySummary,
    ShellInventorySummary,
)
from workgate_protocol.protocol.ids import new_executor_id, new_session_id


@pytest.mark.asyncio
async def test_control_runtime_restores_only_durable_product_facts(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=state_dir,
    )
    first = build_control_runtime(settings)

    assert first.control_state.state_store is first.state_store
    assert first.oauth_state.state_store is first.state_store

    await first.start()
    executor_id = new_executor_id()
    session_id = new_session_id()
    credential = new_executor_credential()
    trust = ExecutorTrustRecord(
        executor_id=executor_id,
        name="laptop",
        credential_verifier=executor_credential_verifier(credential),
        created_at=10,
    )
    session = ControlSessionRecord(
        session_id=session_id,
        executor_id=executor_id,
        workdir="/home/user/src/workgate",
        label="workgate",
        status="active",
        created_at=20,
        updated_at=30,
    )
    approved_client = OAuthClient(
        client_id="approved",
        redirect_uris=["https://client.example/callback"],
        client_name="Approved client",
        created_at=40,
        approved_at=50,
    )

    first.control_state.put_executor(trust)
    first.control_state.put_session(session)
    first.oauth_state.clients[approved_client.client_id] = approved_client
    persist_approved_clients(
        first.oauth_state.clients,
        state_store=first.oauth_state.state_store,
    )
    first.oauth_state.codes["transient"] = AuthCode(
        code="transient",
        client_id=approved_client.client_id,
        redirect_uri="https://client.example/callback",
        scope="shell:read",
        resource="https://workgate.example/mcp",
        code_challenge="challenge",
        code_challenge_method="S256",
    )
    marker = first.human_ui_runtime.terminal_connections.reserve(4)
    assert marker is not None
    await first.executor_transport.hello(
        credential,
        ExecutorHelloRequest(
            runtime=ExecutorRuntimeSummary(workgate_version=__version__),
            default_workdir="/workspace",
            sessions=(),
            shells=(),
            jobs=(),
        ),
    )
    first_seen = await first.executor_transport.last_seen_at(executor_id)
    assert isinstance(first_seen, float)
    pending_call = asyncio.create_task(
        first.executor_transport.call(executor_id, "shell.run")
    )
    await asyncio.sleep(0)
    assert await first.executor_transport.pending_count(executor_id) == 1

    await first.aclose()
    with pytest.raises(ExecutorTransportClosedError):
        await pending_call

    assert first.control_state.snapshot_executors() == {}
    assert first.control_state.snapshot_sessions() == {}
    assert first.oauth_state.clients == {}
    assert first.oauth_state.codes == {}

    second = build_control_runtime(settings)
    await second.start()
    try:
        restored_trust = second.control_state.snapshot_executors()[executor_id]
        assert restored_trust == trust.model_copy(
            update={"last_seen_at": first_seen}
        )
        assert (
            await second.executor_transport.last_seen_at(executor_id)
            == first_seen
        )
        assert second.control_state.snapshot_sessions() == {session_id: session}
        assert second.oauth_state.clients == {
            approved_client.client_id: approved_client
        }
        assert second.oauth_state.codes == {}
        assert second.human_ui_runtime.terminal_connections.active_count() == 0
        assert await second.executor_transport.pending_count(executor_id) == 0
        assert not await second.executor_transport.is_online(executor_id)
        assert await second.executor_transport.inventory(executor_id) is None

        reconnect = ExecutorHelloRequest(
            runtime=ExecutorRuntimeSummary(workgate_version=__version__),
            default_workdir="/workspace",
            capabilities=("session",),
            sessions=(
                SessionInventorySummary(
                    session_id=session_id,
                    workdir="/home/user/src/workgate",
                    has_persistent_shells=True,
                    has_active_jobs=True,
                ),
            ),
            shells=(
                ShellInventorySummary(
                    shell_id="shell-after-restart", session_id=session_id
                ),
            ),
            jobs=(
                JobInventorySummary(
                    job_id="job-after-restart",
                    session_id=session_id,
                    status="running",
                ),
            ),
        )
        await second.executor_transport.hello(credential, reconnect)
        assert (
            await second.executor_transport.inventory(executor_id) == reconnect
        )
        assert await second.executor_transport.is_online(executor_id)
    finally:
        await second.aclose()


@pytest.mark.asyncio
async def test_control_backup_copy_restores_trust_session_and_oauth_secret(
    tmp_path: Path,
) -> None:
    source_state = tmp_path / "source-state"
    source_data = tmp_path / "source-data"
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=source_state,
        data_dir=source_data,
    )
    runtime = build_control_runtime(settings)
    await runtime.start()

    executor_id = new_executor_id()
    session_id = new_session_id()
    credential = new_executor_credential()
    trust = ExecutorTrustRecord(
        executor_id=executor_id,
        name="backup-executor",
        credential_verifier=executor_credential_verifier(credential),
        created_at=10,
    )
    session = ControlSessionRecord(
        session_id=session_id,
        executor_id=executor_id,
        workdir=str(tmp_path),
        status="active",
        created_at=20,
        updated_at=20,
    )
    approved_client = OAuthClient(
        client_id="backup-client",
        redirect_uris=["https://client.example/callback"],
        client_name="Backup client",
        created_at=30,
        approved_at=40,
    )

    runtime.control_state.put_executor(trust)
    runtime.control_state.put_session(session)
    runtime.oauth_state.clients[approved_client.client_id] = approved_client
    persist_approved_clients(
        runtime.oauth_state.clients,
        state_store=runtime.oauth_state.state_store,
    )
    signing_secret = oauth_signing_secret(resolve_control_config(settings))
    source_data.mkdir(parents=True, exist_ok=True)
    (source_data / "backup-marker").write_text("payload\n", encoding="utf-8")
    await runtime.aclose()

    restored_state = tmp_path / "restored-state"
    restored_data = tmp_path / "restored-data"
    shutil.copytree(source_state, restored_state)
    shutil.copytree(source_data, restored_data)
    restored_settings = Settings(
        default_workdir=tmp_path,
        state_dir=restored_state,
        data_dir=restored_data,
    )
    restored = build_control_runtime(restored_settings)
    await restored.start()
    try:
        assert restored.control_state.snapshot_executors() == {
            executor_id: trust
        }
        assert restored.control_state.snapshot_sessions() == {
            session_id: session
        }
        assert restored.oauth_state.clients == {
            approved_client.client_id: approved_client
        }
        assert (restored_data / "backup-marker").read_text(
            encoding="utf-8"
        ) == ("payload\n")
        assert (
            oauth_signing_secret(resolve_control_config(restored_settings))
            == signing_secret
        )

        hello = ExecutorHelloRequest(
            runtime=ExecutorRuntimeSummary(workgate_version=__version__),
            default_workdir="/workspace",
            sessions=(
                SessionInventorySummary(
                    session_id=session_id,
                    workdir=str(tmp_path),
                ),
            ),
            shells=(),
            jobs=(),
        )
        await restored.executor_transport.hello(credential, hello)
        assert await restored.executor_transport.is_online(executor_id)
    finally:
        await restored.aclose()


@pytest.mark.asyncio
async def test_executor_trust_survives_seven_day_control_shutdown(
    tmp_path: Path,
) -> None:
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
    )
    executor_id = new_executor_id()
    credential = new_executor_credential()
    hello = ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        default_workdir="/workspace",
        sessions=(),
        shells=(),
        jobs=(),
    )

    first = build_control_runtime(settings)
    first.executor_transport._wall_clock = lambda: 1_000.0
    await first.start()
    first.control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="week-offline",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1_000.0,
        )
    )
    await first.executor_transport.hello(credential, hello)
    await first.aclose()

    seven_days_later = 1_000.0 + 7 * 24 * 60 * 60
    second = build_control_runtime(settings)
    second.executor_transport._wall_clock = lambda: seven_days_later
    await second.start()
    try:
        assert not await second.executor_transport.is_online(executor_id)
        assert (
            await second.executor_transport.last_seen_at(executor_id) == 1_000.0
        )
        fleet = await second.executor_fleet.list()
        assert len(fleet.executors) == 1
        assert fleet.executors[0].online is False
        assert fleet.executors[0].last_seen_at == 1_000.0

        await second.executor_transport.hello(credential, hello)

        assert await second.executor_transport.is_online(executor_id)
        assert (
            await second.executor_transport.last_seen_at(executor_id)
            == seven_days_later
        )
        assert (
            second.control_state.snapshot_executors()[executor_id].revoked_at
            is None
        )
    finally:
        await second.aclose()


@pytest.mark.asyncio
async def test_control_runtime_start_failure_discards_control_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=state_dir,
    )
    seed = build_control_runtime(settings)
    seed.control_state.start()
    record = ExecutorTrustRecord(
        executor_id=new_executor_id(),
        name="executor",
        credential_verifier=executor_credential_verifier(
            new_executor_credential()
        ),
        created_at=10,
    )
    seed.control_state.put_executor(record)
    seed.control_state.close()

    runtime = build_control_runtime(settings)

    async def fail_start() -> None:
        assert runtime.control_state.snapshot_executors() == {
            record.executor_id: record
        }
        raise RuntimeError("managed jobs start failed")

    monkeypatch.setattr(runtime.managed_jobs_runtime, "start", fail_start)

    with pytest.raises(RuntimeError, match="managed jobs start failed"):
        await runtime.start()

    assert runtime.control_state.snapshot_executors() == {}
    with pytest.raises(RuntimeError, match="not running"):
        runtime.control_state.put_executor(record)


@pytest.mark.asyncio
async def test_authenticated_hello_does_not_wait_for_post_hello_executor_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = build_control_runtime(
        Settings(default_workdir=tmp_path, state_dir=tmp_path / "state")
    )
    await runtime.start()
    executor_id = new_executor_id()
    credential = new_executor_credential()
    runtime.control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1,
        )
    )
    cleanup_started = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def reconcile_abandonments(*, executor_id: str | None = None) -> None:
        assert executor_id is not None
        cleanup_started.set()
        result = await runtime.executor_transport.call(
            executor_id,
            "transfer_abandon_import",
            {
                "transfer_id": "copy_" + "a" * 22,
                "kind": "file",
                "import_path": "dst.bin",
            },
        )
        assert result.ok is True
        cleanup_finished.set()

    monkeypatch.setattr(
        runtime.session_copy_service,
        "reconcile_abandonments",
        reconcile_abandonments,
    )
    hello = ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(workgate_version=__version__),
        default_workdir="/workspace",
        sessions=(),
        shells=(),
        jobs=(),
    )
    try:
        response = await asyncio.wait_for(
            runtime.executor_transport.hello(credential, hello), timeout=0.5
        )
        assert response.poll_timeout_s > 0
        await asyncio.wait_for(cleanup_started.wait(), timeout=0.5)
        assert not cleanup_finished.is_set()
        assert await runtime.executor_transport.pending_count(executor_id) == 1

        command = await asyncio.wait_for(
            runtime.executor_transport.poll(credential), timeout=0.5
        )
        assert command is not None
        assert command.op == "transfer_abandon_import"
        await runtime.executor_transport.submit_result(
            credential,
            ExecutorResult(
                id=command.id,
                ok=True,
                result={"safe_to_forget": True},
            ),
        )
        await asyncio.wait_for(cleanup_finished.wait(), timeout=0.5)
    finally:
        await runtime.aclose()
