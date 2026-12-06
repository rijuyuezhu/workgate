"""Executor-owned durable state and execution-session service composition."""

from dataclasses import dataclass

from workgate_core.config.executor import ExecutorConfig
from workgate_core.persistence import FileStateStore

from .tool_session.store import SessionPathResolver, ToolSessionStore


@dataclass(frozen=True)
class RuntimeServices:
    """Executor process services that own execution-session state."""

    state_store: FileStateStore
    tool_session_store: ToolSessionStore


def build_runtime_services(
    config: ExecutorConfig,
    *,
    path_resolver: SessionPathResolver | None = None,
) -> RuntimeServices:
    """Construct executor state and execution-session services without installing them."""
    state_store = FileStateStore(lambda: config.state_dir)
    tool_session_store = ToolSessionStore(
        state_store=state_store,
        path_resolver=path_resolver,
        default_workdir=config.default_workdir,
        max_session_snapshots=config.max_session_snapshots,
        max_session_snapshot_bytes=config.max_session_snapshot_bytes,
    )
    return RuntimeServices(
        state_store=state_store,
        tool_session_store=tool_session_store,
    )
