"""Live Control HTTP MCP selection and read-only discovery adapter."""

import json
from typing import Any, Literal

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..hosted_chat.durable_tasks import DurableTaskRepository
from ..hosted_chat.external_mcp_policy import control_mcp_catalog
from ..hosted_chat.generation_actor_lease import ActorLease
from ..hosted_chat.machine_permissions import require_machine_scope
from ..hosted_chat.provider_common import ModelToolCall
from .hosted_chat_native_creation import _grant
from .runtime import ControlRuntime

EXTERNAL_MCP_READ_TOOLS = frozenset(
    {
        "list_agent_mcp_servers",
        "search_agent_mcp_tools",
        "inspect_agent_mcp_tool",
    }
)
EXTERNAL_MCP_CALL_TOOL = "call_agent_mcp_tool"
EXTERNAL_MCP_TOOLS = EXTERNAL_MCP_READ_TOOLS | {EXTERNAL_MCP_CALL_TOOL}


class _ListServersArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _SearchToolsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(default="", max_length=500)
    server: str | None = Field(default=None, min_length=1, max_length=128)
    limit: int = Field(default=20, ge=1, le=50)
    refresh: bool = False


class _InspectToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    server: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=256)


class _CallToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    server: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=256)
    args: dict[str, Any] | None = None


_ARG_MODELS: dict[str, type[BaseModel]] = {
    "list_agent_mcp_servers": _ListServersArgs,
    "search_agent_mcp_tools": _SearchToolsArgs,
    "inspect_agent_mcp_tool": _InspectToolArgs,
    "call_agent_mcp_tool": _CallToolArgs,
}

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "list_agent_mcp_servers": (
        "List enabled external Control HTTP MCP servers allowed for this run."
    ),
    "search_agent_mcp_tools": (
        "Search external Control HTTP MCP tool summaries across allowed servers."
    ),
    "inspect_agent_mcp_tool": (
        "Inspect the input schema of one external Control HTTP MCP tool."
    ),
    "call_agent_mcp_tool": (
        "Invoke one external Control HTTP MCP tool on an allowed server."
    ),
}


def _scope_allows(
    scopes: set[str], operation: Literal["read", "execute"], expires: int | None
) -> bool:
    try:
        require_machine_scope(scopes, operation, expires=expires)
    except PermissionError:
        return False
    return True


def _envelope(result: dict[str, Any]) -> dict[str, Any]:
    return CallToolResult(
        structured_content=result,
        content=[
            TextContent(
                type="text",
                text=json.dumps(result, ensure_ascii=False, allow_nan=False),
            )
        ],
    ).model_dump(mode="json", by_alias=True, exclude_none=True)


def _definition(name: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": _TOOL_DESCRIPTIONS[name],
            "parameters": _ARG_MODELS[name].model_json_schema(),
        },
    }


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


def external_mcp_definitions(
    runtime: ControlRuntime,
    repository: DurableTaskRepository,
    lease: ActorLease,
    *,
    scopes: set[str],
    expires: int | None,
    include_execute: bool = False,
) -> list[dict[str, Any]]:
    """Advertise Control HTTP MCP tools only when live servers are eligible."""
    if repository.database.root != runtime.config.state_dir / "hosted-chat":
        raise PermissionError(
            "External MCP actor belongs to another Control runtime"
        )
    grant_scopes, grant_expires = _grant(runtime, lease.owner, scopes, expires)
    capped_scopes, capped_expires = repository.cap_grant(
        grant_scopes, grant_expires
    )
    if not _scope_allows(capped_scopes, "read", capped_expires):
        return []
    eligible = eligible_control_servers(
        runtime,
        repository,
        lease,
        scopes=scopes,
        expires=expires,
        operation="read",
    )
    if not eligible:
        return []
    names = [
        "list_agent_mcp_servers",
        "search_agent_mcp_tools",
        "inspect_agent_mcp_tool",
    ]
    if include_execute and _scope_allows(
        capped_scopes, "execute", capped_expires
    ):
        names.append(EXTERNAL_MCP_CALL_TOOL)
    return [_definition(name) for name in names]


def validate_external_mcp_call(call: ModelToolCall) -> dict[str, Any]:
    """Validate arguments for one external Control HTTP MCP tool call."""
    model = _ARG_MODELS.get(call.name)
    if model is None:
        raise ValueError(f"Unsupported external MCP tool: {call.name}")
    if not isinstance(call.arguments, dict):
        raise ValueError("External MCP tool arguments must be an object")
    try:
        validated = model.model_validate(call.arguments)
    except ValidationError as exc:
        raise ValueError(f"Invalid {call.name} arguments") from exc
    return validated.model_dump()


async def execute_external_mcp_read(
    runtime: ControlRuntime,
    repository: DurableTaskRepository,
    lease: ActorLease,
    call: ModelToolCall,
    *,
    scopes: set[str],
    expires: int | None,
) -> dict[str, Any]:
    """Execute one read-only Control HTTP MCP discovery call within eligible servers."""
    if call.name not in EXTERNAL_MCP_READ_TOOLS:
        raise ValueError(
            f"Unsupported read-only external MCP tool: {call.name}"
        )
    args = validate_external_mcp_call(call)
    eligible = eligible_control_servers(
        runtime,
        repository,
        lease,
        scopes=scopes,
        expires=expires,
        operation="read",
    )
    if not eligible:
        raise PermissionError("No external MCP servers are eligible")

    if call.name == "list_agent_mcp_servers":
        payload: dict[str, Any] = {
            "servers": [
                {"name": name, "plane": "control", "enabled": True}
                for name in sorted(eligible)
            ]
        }
        return _envelope(payload)

    if call.name == "inspect_agent_mcp_tool":
        server = args["server"]
        if server not in eligible:
            raise PermissionError(
                f"External MCP server {server} is not eligible"
            )
        result = await runtime.agent_bridge.inspect_tool(
            server, args["tool"], session_id=None
        )
        after = eligible_control_servers(
            runtime,
            repository,
            lease,
            scopes=scopes,
            expires=expires,
            operation="read",
        )
        if server not in after:
            raise PermissionError(
                f"External MCP server {server} was revoked during inspection"
            )
        return _envelope(result)

    # search_agent_mcp_tools: query only eligible servers so non-eligible
    # Control servers are never probed.
    requested_server = args["server"]
    if requested_server is not None:
        if requested_server not in eligible:
            raise PermissionError(
                f"External MCP server {requested_server} is not eligible"
            )
        targets = [requested_server]
    else:
        targets = sorted(eligible)

    limit = args["limit"]
    tools: list[dict[str, Any]] = []
    truncated = False
    for server in targets:
        page = await runtime.agent_bridge.search_tools(
            args["query"],
            server=server,
            limit=limit,
            refresh=args["refresh"],
            session_id=None,
        )
        rows = page.get("tools") or []
        for row in rows:
            if len(tools) < limit:
                tools.append(row)
            else:
                truncated = True
                break
        if page.get("truncated"):
            truncated = True
        if len(tools) >= limit:
            break

    after = eligible_control_servers(
        runtime,
        repository,
        lease,
        scopes=scopes,
        expires=expires,
        operation="read",
    )
    if not set(targets).issubset(after):
        raise PermissionError(
            "External MCP server selection was revoked during discovery"
        )
    return _envelope({"tools": tools, "truncated": truncated})
