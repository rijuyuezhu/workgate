"""Tests for wiring SqliteStateStore into ControlRuntime via state_backend."""

from pathlib import Path
from typing import Any, cast

import pytest

from workgate_control.control.runtime import build_control_runtime
from workgate_control.control.state import ControlState, ExecutorTrustRecord
from workgate_core.config.settings import Settings
from workgate_core.persistence import (
    FileStateStore,
    SqliteStateStore,
    build_state_store,
)
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.ids import new_executor_id


def test_build_state_store_dispatch(tmp_path: Path) -> None:
    file_store = build_state_store("file", lambda: tmp_path / "f")
    assert isinstance(file_store, FileStateStore)

    sqlite_store = build_state_store("sqlite", lambda: tmp_path / "s")
    assert isinstance(sqlite_store, SqliteStateStore)
    sqlite_store.close()

    with pytest.raises(ValueError, match="unsupported state_backend"):
        build_state_store(cast(Any, "redis"), lambda: tmp_path / "x")


async def test_control_runtime_default_backend_is_file(tmp_path: Path) -> None:
    settings = Settings(
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
        auth_mode="none",
        hosted_chat_enabled=False,
    )
    assert settings.state_backend == "file"
    runtime = build_control_runtime(settings, plugins=())
    assert isinstance(runtime.state_store, FileStateStore)
    await runtime.start()
    await runtime.aclose()


async def test_control_runtime_sqlite_auto_migrates_legacy_file_state(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    data_dir = tmp_path / "data"

    # Seed legacy JSON state via FileStateStore before switching to SQLite.
    legacy_exec_id = new_executor_id()
    legacy_trust = ExecutorTrustRecord(
        executor_id=legacy_exec_id,
        name="legacy-host",
        credential_verifier=executor_credential_verifier(
            new_executor_credential()
        ),
        created_at=100,
    )
    legacy_store = FileStateStore(lambda: state_dir)
    legacy_state = ControlState(legacy_store)
    legacy_state.start()
    legacy_state.put_executor(legacy_trust)
    legacy_state.close()

    # Boot ControlRuntime with state_backend="sqlite": should auto-migrate and back up.
    settings = Settings(
        state_dir=state_dir,
        data_dir=data_dir,
        state_backend="sqlite",
        auth_mode="none",
        hosted_chat_enabled=False,
    )
    runtime1 = build_control_runtime(settings, plugins=())
    assert isinstance(runtime1.state_store, SqliteStateStore)
    await runtime1.start()
    try:
        assert runtime1.control_state.snapshot_executors() == {
            legacy_exec_id: legacy_trust
        }
        assert (state_dir / "state.db").is_file()
        assert (
            state_dir / ".pre-sqlite-backup" / "control" / "executors.json"
        ).is_file()

        # Add a second executor directly into SQLite.
        new_exec_id = new_executor_id()
        new_trust = ExecutorTrustRecord(
            executor_id=new_exec_id,
            name="sqlite-host",
            credential_verifier=executor_credential_verifier(
                new_executor_credential()
            ),
            created_at=200,
        )
        runtime1.control_state.put_executor(new_trust)
    finally:
        await runtime1.aclose()

    # Restart a fresh ControlRuntime on SQLite and verify both records persist.
    runtime2 = build_control_runtime(settings, plugins=())
    await runtime2.start()
    try:
        assert runtime2.control_state.snapshot_executors() == {
            legacy_exec_id: legacy_trust,
            new_exec_id: new_trust,
        }
    finally:
        await runtime2.aclose()
