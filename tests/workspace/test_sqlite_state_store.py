"""Tests for SqliteStateStore parity, ACID transactions, concurrency, and migration."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from workgate.control.state import ControlState, ExecutorTrustRecord
from workgate.persistence import (
    FileStateStore,
    SqliteStateStore,
    StateStore,
)
from workgate.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate.protocol.ids import new_executor_id


def _make_store(kind: str, root: Path) -> StateStore:
    if kind == "file":
        return FileStateStore(lambda: root)
    return SqliteStateStore(lambda: root)


@pytest.mark.parametrize("kind", ["file", "sqlite"])
def test_state_store_read_write_remove_and_iteration_parity(
    tmp_path: Path, kind: str
) -> None:
    root = tmp_path / f"state-{kind}"
    store = _make_store(kind, root)
    try:
        # Absent read returns None.
        assert store.read_json(store.layout.jobs_store_path) is None

        # Round-trip JSON write/read and overwrite.
        store.write_json(store.layout.jobs_store_path, {"b": 2, "a": 1})
        assert store.read_json(store.layout.jobs_store_path) == {"a": 1, "b": 2}
        store.write_json(store.layout.jobs_store_path, {"a": 3})
        assert store.read_json(store.layout.jobs_store_path) == {"a": 3}

        # Bounded read enforcement.
        with pytest.raises(ValueError, match="Refusing to read"):
            store.read_json(store.layout.jobs_store_path, max_bytes=2)

        # Reject NaN / Infinity.
        with pytest.raises(ValueError):
            store.write_json(store.layout.jobs_store_path, {"x": float("nan")})

        # Reject path escape outside root.
        with pytest.raises(ValueError, match="escapes configured root"):
            store.read_json(tmp_path / "outside.json")

        # Nested directory + file iteration in stable sorted order.
        store.write_json(
            store.layout.control_task_path("task_b"), {"id": "task_b"}
        )
        store.write_json(
            store.layout.control_task_path("task_a"), {"id": "task_a"}
        )
        store.write_json(store.layout.control_executors_path, {"executors": []})

        assert list(store.iter_directories(store.layout.control_dir)) == [
            store.layout.control_tasks_dir
        ]
        assert list(store.iter_files(store.layout.control_tasks_dir)) == [
            store.layout.control_task_path("task_a"),
            store.layout.control_task_path("task_b"),
        ]
        assert list(store.iter_files(store.layout.control_dir)) == [
            store.layout.control_executors_path
        ]

        # Iterating a file path as a directory raises OSError.
        with pytest.raises(OSError):
            list(store.iter_files(store.layout.jobs_store_path))
        with pytest.raises(OSError):
            list(store.iter_directories(store.layout.jobs_store_path))

        # Reading a directory path as a file raises OSError.
        with pytest.raises(OSError):
            store.read_json(store.layout.control_dir)

        # Removing non-empty directory without recursive raises OSError.
        with pytest.raises(OSError):
            store.remove(store.layout.control_tasks_dir, recursive=False)

        # Recursive remove clears the subtree.
        store.remove(store.layout.control_tasks_dir, recursive=True)
        assert list(store.iter_files(store.layout.control_tasks_dir)) == []
        assert store.read_json(store.layout.control_task_path("task_a")) is None

        # Single-file remove and idempotent remove of absent path.
        store.remove(store.layout.jobs_store_path)
        assert store.read_json(store.layout.jobs_store_path) is None
        store.remove(store.layout.jobs_store_path)
    finally:
        if isinstance(store, SqliteStateStore):
            store.close()


def test_sqlite_wal_mode_schema_version_and_permissions(tmp_path: Path) -> None:
    root = tmp_path / "sqlite-state"
    with SqliteStateStore(lambda: root) as store:
        assert store.schema_version() == 1
        assert store.db_path == root.resolve() / "state.db"

        conn = sqlite3.connect(str(store.db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

        if os.name != "nt":
            assert (root.stat().st_mode & 0o777) == 0o700
            assert (store.db_path.stat().st_mode & 0o777) == 0o600


def test_sqlite_constructor_and_hierarchy_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid db_filename"):
        SqliteStateStore(lambda: tmp_path, db_filename="sub/state.db")
    with pytest.raises(ValueError, match="busy_timeout_ms"):
        SqliteStateStore(lambda: tmp_path, busy_timeout_ms=0)

    root = tmp_path / "hierarchy"
    with SqliteStateStore(lambda: root) as store:
        # Root itself cannot be read/written as a file.
        with pytest.raises(OSError):
            store.read_json(root)
        with pytest.raises(OSError):
            store.write_json(root, {"root": True})

        # Special LIKE wildcard chars in directory names are escaped properly.
        special_dir = root / "dir_with_%_wildcards"
        store.write_json(special_dir / "item.json", {"ok": True})
        assert list(store.iter_directories(root)) == [special_dir]
        assert list(store.iter_files(special_dir)) == [
            special_dir / "item.json"
        ]

        # Writing to a virtual directory path or under an existing file fails.
        with pytest.raises(OSError):
            store.write_json(special_dir, {"conflict": True})
        with pytest.raises(OSError):
            store.write_json(special_dir / "item.json" / "child.json", {"x": 1})

        # Removing non-empty root without recursive fails; recursive clears all.
        with pytest.raises(OSError):
            store.remove(root, recursive=False)
        store.remove(root, recursive=True)
        assert list(store.iter_directories(root)) == []
        store.remove(root, recursive=False)


def test_sqlite_transaction_rollback_and_nested_savepoints(
    tmp_path: Path,
) -> None:
    root = tmp_path / "tx-state"
    with SqliteStateStore(lambda: root) as store:
        doc = root / "control" / "counter.json"
        store.write_json(doc, {"count": 1})

        # Outermost transaction rollback restores previous state.
        with pytest.raises(RuntimeError, match="boom"), store.transaction(doc):
            store.write_json(doc, {"count": 99})
            raise RuntimeError("boom")
        assert store.read_json(doc) == {"count": 1}

        # Nested savepoint rollback leaves outer writes intact.
        with store.transaction(doc):
            store.write_json(doc, {"count": 2})
            with (
                pytest.raises(ValueError, match="inner-fail"),
                store.transaction(doc),
            ):
                store.write_json(doc, {"count": 999})
                raise ValueError("inner-fail")
            assert store.read_json(doc) == {"count": 2}
        assert store.read_json(doc) == {"count": 2}


def test_sqlite_multithread_transaction_serialization(tmp_path: Path) -> None:
    root = tmp_path / "mt-state"
    with SqliteStateStore(lambda: root) as store:
        doc = root / "counter.json"
        store.write_json(doc, {"count": 0})
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(25):
                    with store.transaction(doc):
                        current = store.read_json(doc)
                        assert isinstance(current, dict)
                        store.write_json(doc, {"count": current["count"] + 1})
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert store.read_json(doc) == {"count": 100}


def test_sqlite_cross_process_transaction_serialization(tmp_path: Path) -> None:
    root = tmp_path / "mp-state"
    with SqliteStateStore(lambda: root) as store:
        doc = root / "counter.json"
        store.write_json(doc, {"count": 0})

    worker_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from workgate.persistence import SqliteStateStore\n"
        "root = Path(sys.argv[1])\n"
        "doc = root / 'counter.json'\n"
        "with SqliteStateStore(lambda: root) as store:\n"
        "    for _ in range(20):\n"
        "        with store.transaction(doc):\n"
        "            cur = store.read_json(doc)\n"
        "            store.write_json(doc, {'count': cur['count'] + 1})\n"
    )

    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(root)])
        for _ in range(3)
    ]
    for proc in procs:
        assert proc.wait(timeout=30) == 0

    with SqliteStateStore(lambda: root) as store:
        assert store.read_json(root / "counter.json") == {"count": 60}


def test_sqlite_migrate_from_file_store_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "migrate-state"
    file_store = FileStateStore(lambda: root)
    file_store.write_json(file_store.layout.jobs_store_path, {"jobs": [1, 2]})
    file_store.write_json(
        file_store.layout.control_task_path("task_1"),
        {"task_id": "task_1", "status": "active"},
    )
    # Non-.json files (.json.bak) should be ignored.
    (root / "jobs.json.bak").write_text('{"ignored": true}\n', encoding="utf-8")

    with SqliteStateStore(lambda: root) as sqlite_store:
        report1 = sqlite_store.migrate_from_file_store(backup=True)
        assert report1.migrated_count == 2
        assert report1.skipped_count == 0
        assert report1.backup_dir is not None
        assert (report1.backup_dir / "jobs.json").is_file()
        assert (
            report1.backup_dir / "control" / "tasks" / "task_1.json"
        ).is_file()
        assert sqlite_store.read_json(sqlite_store.layout.jobs_store_path) == {
            "jobs": [1, 2]
        }
        assert sqlite_store.read_json(
            sqlite_store.layout.control_task_path("task_1")
        ) == {"task_id": "task_1", "status": "active"}

        # Second pass without overwrite is a no-op with no extra backup.
        report2 = sqlite_store.migrate_from_file_store(backup=True)
        assert report2.migrated_count == 0
        assert report2.skipped_count == 2
        assert report2.backup_dir is None

        # Overwrite pass re-imports updated JSON and allocates a fresh backup dir.
        file_store.write_json(
            file_store.layout.jobs_store_path, {"jobs": [1, 2, 3]}
        )
        report3 = sqlite_store.migrate_from_file_store(
            backup=True, overwrite=True
        )
        assert report3.migrated_count == 2
        assert report3.backup_dir is not None
        assert report3.backup_dir != report1.backup_dir
        assert sqlite_store.read_json(sqlite_store.layout.jobs_store_path) == {
            "jobs": [1, 2, 3]
        }


def test_sqlite_migrate_empty_root(tmp_path: Path) -> None:
    root = tmp_path / "empty-state"
    with SqliteStateStore(lambda: root) as store:
        report = store.migrate_from_file_store()
        assert report.migrated_count == 0
        assert report.skipped_count == 0
        assert report.backup_dir is None
        assert report.migrated_paths == ()


def test_control_state_works_seamlessly_on_sqlite_state_store(
    tmp_path: Path,
) -> None:
    root = tmp_path / "control-sqlite"
    exec_id = new_executor_id()
    cred = new_executor_credential()

    with SqliteStateStore(lambda: root) as store1:
        state1 = ControlState(store1)
        state1.start()
        trust = ExecutorTrustRecord(
            executor_id=exec_id,
            name="dom-sqlite",
            credential_verifier=executor_credential_verifier(cred),
            created_at=10,
        )
        state1.put_executor(trust)
        state1.close()

    # Reopen from a fresh SqliteStateStore instance and verify persistence.
    with SqliteStateStore(lambda: root) as store2:
        state2 = ControlState(store2)
        state2.start()
        assert state2.snapshot_executors() == {exec_id: trust}
        state2.close()
