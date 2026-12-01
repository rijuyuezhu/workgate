"""Live Control HTTP MCP selection; no dispatch or approval grant."""

from typing import Literal

from ..hosted_chat.durable_tasks import DurableTaskRepository
from ..hosted_chat.external_mcp_policy import control_mcp_catalog
from ..hosted_chat.generation_actor_lease import ActorLease
from .hosted_chat_native_creation import _grant
from .runtime import ControlRuntime


def eligible_control_servers(
    runtime: ControlRuntime,
    repository: DurableTaskRepository,
    lease: ActorLease,
    *,
    scopes: set[str],
    expires: int | None,
    operation: Literal["read", "execute"],
) -> frozenset[str]:
    """Re-read deployment registration and live actor authority on each use."""
    if repository.database.root != runtime.config.state_dir / "hosted-chat":
        raise PermissionError(
            "External MCP actor belongs to another Control runtime"
        )
    scopes, expires = _grant(runtime, lease.owner, scopes, expires)
    catalog = control_mcp_catalog(
        runtime.config.agent_config_dir,
        enabled=runtime.config.agent_bridge_enabled,
    )
    registered = frozenset(
        row["name"] for row in catalog["servers"] if row["enabled"]
    )
    return repository.external_mcp_selection(
        lease,
        scopes=scopes,
        expires=expires,
        operation=operation,
        registered=registered,
    )
