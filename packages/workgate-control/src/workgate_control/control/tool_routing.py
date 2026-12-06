"""Control catalog adapters that route machine-facing tools to bound executors."""

from dataclasses import replace
from functools import wraps
from typing import Any

from mcp.types import CallToolResult
from pydantic import ValidationError

from workgate_core.agent_bridge.management import ManagedMcpConfig
from workgate_core.tools.contracts import McpToolContext, ToolRegistry
from workgate_core.tools.declarative import (
    DeclarativeToolRegistry,
    ToolDefinition,
)
from workgate_core.tools.machine import MACHINE_TOOL_NAMES
from workgate_protocol.errors import PublicToolValueError

from .agent_bridge import ControlAgentBridgeService
from .audit import ControlAuditService
from .executors import ControlExecutorFleetService
from .jobs import ControlJobService
from .sessions import ControlSessionCoordinator
from .task_state import ControlTaskService
from .transfers.downloads import ControlDownloadService
from .transfers.session_copy import ControlSessionCopyService

_MACHINE_TOOL_NAMES = MACHINE_TOOL_NAMES
_SESSION_CONTROL_TOOLS = frozenset(
    {
        "session_start",
        "session_change_workdir",
        "session_end",
        "session_copy",
        "session_retention_preview",
        "session_retention_cleanup",
    }
)
_EXECUTOR_CONTROL_TOOLS = frozenset({"executor"})
_DOWNLOAD_CONTROL_TOOLS = frozenset(
    {"create_file_link", "list_file_links", "revoke_file_link"}
)
_TASK_CONTROL_TOOLS = frozenset({"task", "task_plan"})
_TODO_CONTROL_TOOLS = frozenset({"read_todos", "write_todos"})
_AUDIT_CONTROL_TOOLS = frozenset({"audit_tail"})
_JOB_CONTROL_TOOLS = frozenset({"job"})
_AGENT_MCP_CONTROL_TOOLS = frozenset(
    {
        "agent_config_status",
        "list_agent_mcp_servers",
        "search_agent_mcp_tools",
        "inspect_agent_mcp_tool",
        "call_agent_mcp_tool",
        "manage_agent_mcp_server",
        "manage_agent_skill",
    }
)


class ControlToolRouter:
    """Single control-side dispatch seam for session and machine tool calls."""

    def __init__(
        self,
        sessions: ControlSessionCoordinator,
        session_copy: ControlSessionCopyService,
        jobs: ControlJobService,
        downloads: ControlDownloadService,
        executors: ControlExecutorFleetService,
        tasks: ControlTaskService,
        audit: ControlAuditService,
        agent_bridge: ControlAgentBridgeService,
    ) -> None:
        self._sessions = sessions
        self._session_copy = session_copy
        self._jobs = jobs
        self._downloads = downloads
        self._executors = executors
        self._tasks = tasks
        self._audit = audit
        self._agent_bridge = agent_bridge

    async def invoke(self, tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "executor":
            return await self._executors.execute(
                action=str(args.get("action", "list")),
                executor_id=(
                    None
                    if args.get("executor_id") is None
                    else str(args["executor_id"])
                ),
                name=None if args.get("name") is None else str(args["name"]),
            )
        if tool_name == "session_retention_cleanup":
            result = await self._sessions.cleanup_retained_session(
                str(args["session_id"]),
                expected_last_active_at=float(args["expected_last_active_at"]),
            )
            if result["ended"]:
                self._agent_bridge.invalidate_discovery(str(args["session_id"]))
            return result
        if tool_name == "session_retention_preview":
            return await self._sessions.retention_preview(
                limit=int(args.get("limit", 16)),
                offset=int(args.get("offset", 0)),
                executor_id=args.get("executor_id"),
            )
        if tool_name == "session_start":
            task_id = args.get("task_id")
            return await self._sessions.start_session(
                workdir=(
                    str(args["workdir"])
                    if args.get("workdir") is not None
                    else None
                ),
                label=args.get("label"),
                executor_id=args.get("executor_id"),
                task_id=str(task_id) if task_id is not None else None,
            )
        if tool_name == "session_change_workdir":
            result = await self._sessions.change_workdir(
                str(args["session_id"]), str(args["workdir"])
            )
            self._agent_bridge.invalidate_discovery(str(args["session_id"]))
            return result
        if tool_name == "session_end":
            session_id = str(args["session_id"])
            result = await self._sessions.end_session(
                session_id, force=bool(args.get("force", False))
            )
            self._agent_bridge.invalidate_discovery(session_id)
            return result
        if tool_name == "session_copy":
            copy_args = {
                "src_session_id": str(args["src_session_id"]),
                "src_path": str(args["src_path"]),
                "dst_session_id": str(args["dst_session_id"]),
                "dst_path": str(args["dst_path"]),
                "kind": args.get("kind", "auto"),
                "overwrite": bool(args.get("overwrite", False)),
                "chunk_size": args.get("chunk_size"),
            }
            if bool(args.get("background", True)):
                return await self._session_copy.start_background(**copy_args)
            return await self._session_copy.copy(**copy_args)
        if tool_name == "job":
            return await self._jobs.execute(
                session_id=str(args["session_id"]),
                list_jobs=bool(args.get("list_jobs", False)),
                poll=args.get("poll"),
                cancel=args.get("cancel"),
                retry=args.get("retry"),
                include_finished=bool(args.get("include_finished", True)),
                lines=int(args.get("lines", 200)),
                limit=int(args.get("limit", 25)),
                offset=int(args.get("offset", 0)),
            )
        if tool_name == "task":
            action = str(args["action"])
            task_id = args.get("task_id")
            report_fields = {
                "label": args.get("label"),
                "objective": args.get("objective"),
                "summary": args.get("summary"),
                "findings": args.get("findings"),
                "next_action": args.get("next_action"),
                "blockers": args.get("blockers"),
            }
            if action == "create":
                if task_id is not None:
                    raise ValueError("task_id is not valid for action=create")
                if any(
                    report_fields[name] is not None
                    for name in (
                        "summary",
                        "findings",
                        "next_action",
                        "blockers",
                    )
                ):
                    raise ValueError(
                        "action=create accepts only label and objective task fields"
                    )
                return await self._tasks.create_task(
                    label=report_fields["label"],
                    objective=report_fields["objective"],
                )
            if task_id is None:
                raise ValueError(f"task_id is required for action={action}")
            task_id = str(task_id)
            if action == "get":
                if any(value is not None for value in report_fields.values()):
                    raise ValueError(
                        "action=get does not accept mutation fields"
                    )
                return await self._tasks.read_task(task_id)
            if action == "report":
                return await self._tasks.report_progress(
                    task_id,
                    **report_fields,
                )
            if any(value is not None for value in report_fields.values()):
                raise ValueError(
                    f"action={action} does not accept report fields"
                )
            if action == "block":
                return await self._tasks.block_task(task_id)
            if action == "resume":
                return await self._tasks.resume_task(task_id)
            if action == "finish":
                return await self._tasks.finish_task(task_id)
            if action == "cancel":
                return await self._tasks.cancel_task(task_id)
            if action == "delete":
                return await self._tasks.delete_task(task_id)
            raise ValueError(f"unsupported task action: {action}")
        if tool_name == "task_plan":
            return await self._tasks.update_plan(
                str(args["task_id"]),
                steps=args["steps"],
            )
        if tool_name == "read_todos":
            return await self._tasks.read(str(args["task_id"]))
        if tool_name == "write_todos":
            return await self._tasks.write(
                str(args["task_id"]),
                list(args.get("todos") or []),
            )
        if tool_name == "audit_tail":
            task_id = args.get("task_id")
            session_id = args.get("session_id")
            return await self._audit.execute(
                task_id=str(task_id) if task_id is not None else None,
                session_id=str(session_id) if session_id is not None else None,
                limit=int(args.get("limit", 100)),
                event=args.get("event"),
                operation=args.get("operation"),
                search=args.get("search"),
                start_ts=args.get("start_ts"),
                end_ts=args.get("end_ts"),
                sort=str(args.get("sort", "desc")),
                entry_id=args.get("entry_id"),
                include_full_payloads=bool(
                    args.get("include_full_payloads", False)
                ),
            )
        if tool_name == "agent_config_status":
            return await self._agent_bridge.config_status()
        if tool_name == "list_agent_skills":
            return await self._agent_bridge.list_skills(args.get("session_id"))
        if tool_name == "activate_agent_skill":
            return await self._agent_bridge.activate_skill(
                args.get("session_id"), str(args["name"])
            )
        if tool_name == "read_agent_skill_file":
            return await self._agent_bridge.read_skill_file(
                args.get("session_id"), str(args["name"]), str(args["path"])
            )
        if tool_name == "list_agent_mcp_servers":
            return await self._agent_bridge.list_servers(args.get("session_id"))
        if tool_name == "search_agent_mcp_tools":
            return await self._agent_bridge.search_tools(
                str(args.get("query") or ""),
                server=args.get("server"),
                session_id=args.get("session_id"),
                limit=int(args.get("limit", 20)),
                refresh=bool(args.get("refresh", False)),
            )
        if tool_name == "inspect_agent_mcp_tool":
            return await self._agent_bridge.inspect_tool(
                str(args["server"]),
                str(args["tool"]),
                session_id=args.get("session_id"),
            )
        if tool_name == "call_agent_mcp_tool":
            return await self._agent_bridge.call_tool(
                str(args["server"]),
                str(args["tool"]),
                dict(args.get("args") or {}),
                args.get("session_id"),
            )
        if tool_name == "manage_agent_skill":
            return await self._sessions.call_session_tool(
                "agent_skill.manage",
                {
                    "session_id": str(args["session_id"]),
                    "action": str(args["action"]),
                    "name": args.get("name"),
                    "content": args.get("content"),
                    "expected_revision": args.get("expected_revision"),
                },
            )
        if tool_name == "manage_agent_mcp_server":
            try:
                config = (
                    ManagedMcpConfig.model_validate(args["config"])
                    if args.get("config") is not None
                    else None
                )
            except ValidationError:
                raise PublicToolValueError(
                    "Invalid MCP config: use private secret references, not literal credentials"
                ) from None
            return await self._agent_bridge.manage(
                str(args["action"]),
                name=args.get("name"),
                config=config,
                session_id=args.get("session_id"),
            )
        if tool_name == "create_file_link":
            return await self._downloads.create(
                session_id=str(args["session_id"]),
                path=str(args["path"]),
                ttl_s=args.get("ttl_s"),
                filename=args.get("filename"),
                max_downloads=args.get("max_downloads"),
                inline=bool(args.get("inline", False)),
            )
        if tool_name == "list_file_links":
            return await self._downloads.list(
                session_id=str(args["session_id"]),
                include_expired=bool(args.get("include_expired", False)),
            )
        if tool_name == "revoke_file_link":
            return await self._downloads.revoke(
                session_id=str(args["session_id"]), link_id=str(args["link_id"])
            )
        result = await self._sessions.call_session_tool(tool_name, args)
        if tool_name in {"view_image", "gui_state"}:
            return CallToolResult.model_validate(result)
        return result


def route_control_registry(
    registry: ToolRegistry,
    router: ControlToolRouter,
) -> ToolRegistry:
    """Replace only machine/session handlers while preserving public metadata."""
    if not isinstance(registry, DeclarativeToolRegistry):
        return registry
    route_names = (
        _MACHINE_TOOL_NAMES
        | _EXECUTOR_CONTROL_TOOLS
        | _SESSION_CONTROL_TOOLS
        | _DOWNLOAD_CONTROL_TOOLS
        | _TASK_CONTROL_TOOLS
        | _TODO_CONTROL_TOOLS
        | _AUDIT_CONTROL_TOOLS
        | _JOB_CONTROL_TOOLS
        | _AGENT_MCP_CONTROL_TOOLS
    )
    if not any(tool.name in route_names for tool in registry._enabled_tools()):
        return registry
    return _RoutedDeclarativeRegistry(registry, router)


class _RoutedDeclarativeRegistry(ToolRegistry):
    def __init__(
        self,
        registry: DeclarativeToolRegistry,
        router: ControlToolRouter,
    ) -> None:
        self._registry = registry
        self._router = router
        self.name = registry.name

    def _enabled_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            self._route(tool) for tool in self._registry._enabled_tools()
        )

    def _route(self, tool: ToolDefinition) -> ToolDefinition:
        if tool.name not in (
            _MACHINE_TOOL_NAMES
            | _EXECUTOR_CONTROL_TOOLS
            | _SESSION_CONTROL_TOOLS
            | _DOWNLOAD_CONTROL_TOOLS
            | _TASK_CONTROL_TOOLS
            | _TODO_CONTROL_TOOLS
            | _AUDIT_CONTROL_TOOLS
            | _JOB_CONTROL_TOOLS
            | _AGENT_MCP_CONTROL_TOOLS
        ):
            return tool

        @wraps(tool.func)
        async def routed(*args: Any, **kwargs: Any) -> Any:
            bound = tool.signature.bind(*args, **kwargs)
            bound.apply_defaults()
            return await self._router.invoke(tool.name, dict(bound.arguments))

        return replace(tool, func=routed)

    def register_mcp(self, mcp, context: McpToolContext) -> None:
        for tool in self._enabled_tools():
            tool.register_mcp(mcp, context)


def control_machine_tool_names() -> frozenset[str]:
    """Expose the final machine-facing public classification for architecture tests."""
    return _MACHINE_TOOL_NAMES
