"""SQLite (WAL) implementation of the shared private-state contract."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .store import StateLayout

_CURRENT_SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 30_000
_BACKUP_DIR_PREFIX = ".pre-sqlite-backup"


@dataclass(frozen=True)
class MigrationReport:
    """Summary of one JSON-to-SQLite migration pass."""

    migrated_count: int
    skipped_count: int
    backup_dir: Path | None
    migrated_paths: tuple[str, ...]


def _escape_like(prefix: str) -> str:
    """Escape SQLite LIKE wildcard characters using backslash."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split_parent_and_name(key: str) -> tuple[str, str]:
    """Split a normalized POSIX relative key into (parent_dir, name)."""
    if "/" not in key:
        return "", key
    parent, name = key.rsplit("/", 1)
    return parent, name


def _ancestor_keys(key: str) -> tuple[str, ...]:
    """Return all strict ancestor keys for a normalized POSIX key."""
    parts = key.split("/")
    if len(parts) <= 1:
        return ()
    return tuple("/".join(parts[:idx]) for idx in range(1, len(parts)))


class _ThreadDbState(threading.local):
    """Per-thread SQLite connections and transaction nesting depths."""

    def __init__(self) -> None:
        super().__init__()
        self.connections: dict[Path, sqlite3.Connection] = {}
        self.tx_depths: dict[Path, int] = {}


class SqliteStateStore:
    """SQLite (WAL) implementation of the shared private-state contract.

    Stores JSON state documents in a single WAL-mode SQLite database while
    preserving the exact ``StateStore`` protocol contract used by
    ``FileStateStore`` (path containment, bounded reads, deterministic JSON
    serialization, directory/file iteration, and re-entrant cross-process
    transactions).
    """

    def __init__(
        self,
        root_provider: Callable[[], Path],
        *,
        db_filename: str = "state.db",
        busy_timeout_ms: int = _BUSY_TIMEOUT_MS,
    ) -> None:
        if not db_filename or "/" in db_filename or "\\" in db_filename:
            raise ValueError(f"invalid db_filename: {db_filename!r}")
        if busy_timeout_ms <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        self._root_provider = root_provider
        self._db_filename = db_filename
        self._busy_timeout_ms = busy_timeout_ms
        self._local = _ThreadDbState()
        self._guard = threading.Lock()
        self._db_locks: dict[Path, threading.RLock] = {}
        self._initialized_dbs: set[Path] = set()
        self._all_connections: list[sqlite3.Connection] = []

    def __enter__(self) -> SqliteStateStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def layout(self) -> StateLayout:
        """Resolve the current state root lazily so test/config changes are honored."""
        return StateLayout(Path(self._root_provider()).resolve())

    @property
    def db_path(self) -> Path:
        """Return the resolved SQLite database file path for the current root."""
        return self.layout.root / self._db_filename

    def close(self) -> None:
        """Close all SQLite connections opened by this store."""
        with self._guard:
            connections = list(self._all_connections)
            self._all_connections.clear()
            self._initialized_dbs.clear()
        self._local.connections.clear()
        self._local.tx_depths.clear()
        for conn in connections:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def schema_version(self) -> int:
        """Return the highest applied schema version in the current database."""
        db_path = self.db_path
        conn = self._get_connection(db_path)
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _contained(self, path: Path) -> tuple[Path, str]:
        """Resolve *path* within the configured root and return (resolved, posix_key)."""
        root = self.layout.root
        candidate = path if path.is_absolute() else root / path
        resolved_parent = candidate.parent.resolve()
        resolved = (
            candidate.resolve()
            if candidate == root
            else resolved_parent / candidate.name
        )
        try:
            rel = resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"state path escapes configured root: {path}"
            ) from exc
        posix = PurePosixPath(*rel.parts).as_posix() if rel.parts else ""
        return resolved, posix

    def _db_lock(self, db_path: Path) -> threading.RLock:
        with self._guard:
            lock = self._db_locks.get(db_path)
            if lock is None:
                lock = threading.RLock()
                self._db_locks[db_path] = lock
            return lock

    def _ensure_private_root(self, db_path: Path) -> None:
        root = db_path.parent
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            root.chmod(0o700)

    def _configure_connection(
        self, conn: sqlite3.Connection, db_path: Path
    ) -> None:
        conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        with contextlib.suppress(OSError):
            if db_path.exists():
                os.chmod(db_path, 0o600)

    def _apply_migrations(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at REAL NOT NULL,
                    description TEXT NOT NULL
                )
                """
            )
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            current = int(row[0]) if row is not None else 0
            if current < 1:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS state_documents (
                        path TEXT PRIMARY KEY,
                        parent_dir TEXT NOT NULL,
                        name TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        byte_size INTEGER NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_state_documents_parent
                    ON state_documents (parent_dir, name)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at, description)
                    VALUES (?, ?, ?)
                    """,
                    (
                        _CURRENT_SCHEMA_VERSION,
                        time.time(),
                        "initial state_documents table",
                    ),
                )
            conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    def _get_connection(self, db_path: Path) -> sqlite3.Connection:
        conn = self._local.connections.get(db_path)
        if conn is not None:
            return conn
        self._ensure_private_root(db_path)
        conn = sqlite3.connect(
            str(db_path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        self._configure_connection(conn, db_path)
        with self._db_lock(db_path):
            if db_path not in self._initialized_dbs:
                self._apply_migrations(conn)
                with self._guard:
                    self._initialized_dbs.add(db_path)
        with self._guard:
            self._all_connections.append(conn)
        self._local.connections[db_path] = conn
        return conn

    def _has_descendants(self, conn: sqlite3.Connection, key: str) -> bool:
        if not key:
            row = conn.execute(
                "SELECT 1 FROM state_documents LIMIT 1"
            ).fetchone()
            return row is not None
        like_pattern = f"{_escape_like(key)}/%"
        row = conn.execute(
            """
            SELECT 1 FROM state_documents
            WHERE parent_dir = ? OR parent_dir LIKE ? ESCAPE '\\'
            LIMIT 1
            """,
            (key, like_pattern),
        ).fetchone()
        return row is not None

    def _document_exists(self, conn: sqlite3.Connection, key: str) -> bool:
        if not key:
            return False
        row = conn.execute(
            "SELECT 1 FROM state_documents WHERE path = ? LIMIT 1",
            (key,),
        ).fetchone()
        return row is not None

    @contextmanager
    def _write_unit(self, db_path: Path) -> Generator[sqlite3.Connection]:
        """Run one write operation inside the active transaction or a standalone one."""
        depth = self._local.tx_depths.get(db_path, 0)
        if depth > 0:
            yield self._get_connection(db_path)
            return
        with self._db_lock(db_path):
            conn = self._get_connection(db_path)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def read_json(
        self, path: Path, *, max_bytes: int | None = None
    ) -> Any | None:
        """Read one bounded JSON document, returning None when absent."""
        target, key = self._contained(path)
        db_path = self.db_path
        conn = self._get_connection(db_path)
        if not key:
            raise OSError(f"state path is not a regular file: {target}")
        row = conn.execute(
            "SELECT payload, byte_size FROM state_documents WHERE path = ?",
            (key,),
        ).fetchone()
        if row is None:
            if self._has_descendants(conn, key):
                raise OSError(f"state path is not a regular file: {target}")
            return None
        payload, byte_size = str(row[0]), int(row[1])
        if max_bytes is not None and byte_size > max_bytes:
            raise ValueError(
                f"Refusing to read {byte_size} state bytes; max is {max_bytes}"
            )
        return json.loads(payload)

    def write_json(self, path: Path, value: Any) -> None:
        """Atomically write deterministic UTF-8 JSON for *path*."""
        target, key = self._contained(path)
        if not key:
            raise OSError(f"state path is not a regular file: {target}")
        encoded = (
            json.dumps(
                value,
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        byte_size = len(encoded.encode("utf-8"))
        parent_dir, name = _split_parent_and_name(key)
        db_path = self.db_path
        with self._write_unit(db_path) as conn:
            if self._has_descendants(conn, key):
                raise OSError(f"state path is a directory: {target}")
            for ancestor in _ancestor_keys(key):
                if self._document_exists(conn, ancestor):
                    raise OSError(
                        f"state parent path is a regular file: {self.layout.root / ancestor}"
                    )
            conn.execute(
                """
                INSERT INTO state_documents (
                    path, parent_dir, name, payload, byte_size, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    parent_dir = excluded.parent_dir,
                    name = excluded.name,
                    payload = excluded.payload,
                    byte_size = excluded.byte_size,
                    updated_at = excluded.updated_at
                """,
                (key, parent_dir, name, encoded, byte_size, time.time()),
            )

    def remove(self, path: Path, *, recursive: bool = False) -> None:
        """Remove one state document or virtual directory subtree."""
        target, key = self._contained(path)
        db_path = self.db_path
        with self._write_unit(db_path) as conn:
            if not key:
                if not recursive:
                    if self._has_descendants(conn, ""):
                        raise OSError(f"state directory is not empty: {target}")
                    return
                conn.execute("DELETE FROM state_documents")
                return
            deleted = conn.execute(
                "DELETE FROM state_documents WHERE path = ?",
                (key,),
            ).rowcount
            if deleted > 0:
                return
            if not self._has_descendants(conn, key):
                return
            if not recursive:
                raise OSError(f"state directory is not empty: {target}")
            like_pattern = f"{_escape_like(key)}/%"
            conn.execute(
                """
                DELETE FROM state_documents
                WHERE parent_dir = ? OR parent_dir LIKE ? ESCAPE '\\'
                """,
                (key, like_pattern),
            )

    def iter_directories(self, path: Path) -> Iterable[Path]:
        """Return child virtual directories in stable name order."""
        target, key = self._contained(path)
        db_path = self.db_path
        conn = self._get_connection(db_path)
        if key and self._document_exists(conn, key):
            raise OSError(f"state path is not a regular directory: {target}")
        if not key:
            rows = conn.execute(
                "SELECT DISTINCT parent_dir FROM state_documents WHERE parent_dir != ''"
            ).fetchall()
            child_names = sorted({str(row[0]).split("/", 1)[0] for row in rows})
        else:
            prefix = f"{key}/"
            like_pattern = f"{_escape_like(key)}/%"
            rows = conn.execute(
                """
                SELECT DISTINCT parent_dir FROM state_documents
                WHERE parent_dir LIKE ? ESCAPE '\\'
                """,
                (like_pattern,),
            ).fetchall()
            child_names = sorted(
                {
                    str(row[0])[len(prefix) :].split("/", 1)[0]
                    for row in rows
                    if str(row[0]).startswith(prefix)
                }
            )
        return tuple(target / name for name in child_names)

    def iter_files(self, path: Path) -> Iterable[Path]:
        """Return direct child documents in stable name order."""
        target, key = self._contained(path)
        db_path = self.db_path
        conn = self._get_connection(db_path)
        if key and self._document_exists(conn, key):
            raise OSError(f"state path is not a regular directory: {target}")
        rows = conn.execute(
            """
            SELECT name FROM state_documents
            WHERE parent_dir = ?
            ORDER BY name ASC
            """,
            (key,),
        ).fetchall()
        return tuple(target / str(row[0]) for row in rows)

    @contextmanager
    def transaction(self, path: Path) -> Generator[None]:
        """Serialize one ACID transaction across threads and processes."""
        self._contained(path)
        db_path = self.db_path
        lock = self._db_lock(db_path)
        with lock:
            conn = self._get_connection(db_path)
            depth = self._local.tx_depths.get(db_path, 0)
            if depth == 0:
                conn.execute("BEGIN IMMEDIATE")
                self._local.tx_depths[db_path] = 1
                try:
                    yield
                    conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    self._local.tx_depths[db_path] = 0
            else:
                savepoint = f"wg_sp_{depth}"
                conn.execute(f"SAVEPOINT {savepoint}")
                self._local.tx_depths[db_path] = depth + 1
                try:
                    yield
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    raise
                finally:
                    self._local.tx_depths[db_path] = depth

    def _discover_legacy_json_files(self, root: Path) -> list[tuple[Path, str]]:
        """Discover regular JSON files under *root*, skipping symlinks and backups."""
        if not root.exists():
            return []
        discovered: list[tuple[Path, str]] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not name.startswith(_BACKUP_DIR_PREFIX)
                and not (current / name).is_symlink()
            )
            for filename in sorted(filenames):
                if not filename.endswith(".json"):
                    continue
                candidate = current / filename
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                rel = candidate.relative_to(root)
                key = PurePosixPath(*rel.parts).as_posix()
                discovered.append((candidate, key))
        return discovered

    def _allocate_backup_dir(self, root: Path) -> Path:
        base = root / _BACKUP_DIR_PREFIX
        if not base.exists():
            return base
        return root / f"{_BACKUP_DIR_PREFIX}-{int(time.time() * 1000)}"

    def migrate_from_file_store(
        self, *, backup: bool = True, overwrite: bool = False
    ) -> MigrationReport:
        """Import legacy JSON state files from ``layout.root`` into SQLite.

        Safe to run repeatedly: existing keys are skipped unless
        ``overwrite=True``. When ``backup=True`` and at least one file is
        eligible for import, a private backup copy is created before writing.
        """
        root = self.layout.root
        candidates = self._discover_legacy_json_files(root)
        if not candidates:
            return MigrationReport(
                migrated_count=0,
                skipped_count=0,
                backup_dir=None,
                migrated_paths=(),
            )

        db_path = self.db_path
        conn = self._get_connection(db_path)
        existing_keys: set[str] = set()
        if not overwrite:
            rows = conn.execute("SELECT path FROM state_documents").fetchall()
            existing_keys = {str(row[0]) for row in rows}

        to_import: list[tuple[Path, str, Any]] = []
        skipped = 0
        for file_path, key in candidates:
            if not overwrite and key in existing_keys:
                skipped += 1
                continue
            raw_text = file_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
            to_import.append((file_path, key, parsed))

        if not to_import:
            return MigrationReport(
                migrated_count=0,
                skipped_count=skipped,
                backup_dir=None,
                migrated_paths=(),
            )

        backup_dir: Path | None = None
        if backup:
            backup_dir = self._allocate_backup_dir(root)
            backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with contextlib.suppress(OSError):
                backup_dir.chmod(0o700)
            for file_path, key, _ in to_import:
                dest = backup_dir / Path(*key.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(file_path, dest)
                with contextlib.suppress(OSError):
                    os.chmod(dest, 0o600)

        migrated: list[str] = []
        with self.transaction(root):
            for _file_path, key, parsed in to_import:
                self.write_json(root / Path(*key.split("/")), parsed)
                migrated.append(key)

        return MigrationReport(
            migrated_count=len(migrated),
            skipped_count=skipped,
            backup_dir=backup_dir,
            migrated_paths=tuple(migrated),
        )
