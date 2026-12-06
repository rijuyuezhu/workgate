"""Shared durable-state layout and storage primitives."""

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from .sqlite_store import MigrationReport, SqliteStateStore
from .store import (
    FileStateStore,
    StateLayout,
    StateStore,
    get_state_store,
    use_state_store,
)

StateBackend = Literal["file", "sqlite"]


def build_state_store(
    backend: StateBackend, root_provider: Callable[[], Path]
) -> FileStateStore | SqliteStateStore:
    """Construct the configured durable state-store implementation."""
    if backend == "file":
        return FileStateStore(root_provider)
    if backend == "sqlite":
        return SqliteStateStore(root_provider)
    raise ValueError(f"unsupported state_backend: {backend!r}")


__all__ = [
    "FileStateStore",
    "MigrationReport",
    "SqliteStateStore",
    "StateBackend",
    "StateLayout",
    "StateStore",
    "build_state_store",
    "get_state_store",
    "use_state_store",
]
