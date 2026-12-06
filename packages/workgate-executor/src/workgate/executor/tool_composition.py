"""Executor-owned tool service composition."""

import asyncio
import sys
from typing import Any, cast

from workgate_core.config.executor import ExecutorConfig
from workgate_protocol.errors import BrowserUnavailableError

from .agent import ExecutorAgentBridgeService
from .browser import BrowserService, browser_capability_available
from .dashboard import dashboard_snapshot
from .dispatch import ExecutorDispatcher, build_executor_dispatcher
from .fs.files import files_config_from_executor_config
from .fs.files_service import FilesService
from .fs.fs_runner import BlockingFilesystemRunner
from .gui import GuiService, build_gui_service
from .search.composition import build_search_service
from .search.core import SearchPaths
from .secret_scan import SecretScanService
from .shell_service import ShellService
from .tool_session.lifecycle import session_lifecycle_lock
from .tool_session.store import ToolSessionStore
from .transfers.transfer_composition import build_transfer_handlers
from .workspace_connector import WorkspaceConnectorService


def build_executor_tool_dispatcher(
    config: ExecutorConfig,
    store: ToolSessionStore,
    *,
    shell_service: ShellService | None = None,
    agent_bridge_service: ExecutorAgentBridgeService | None = None,
    browser_service: BrowserService | None = None,
    gui_service: GuiService | None = None,
    fs_runner: BlockingFilesystemRunner | None = None,
) -> ExecutorDispatcher:
    """Bind executor-local Search and Files into the final dispatcher."""
    runner = fs_runner if fs_runner is not None else BlockingFilesystemRunner()
    search_service = build_search_service(config, store, fs_runner=runner)
    files_service = FilesService(
        files_config_from_executor_config(config), store, fs_runner=runner
    )
    connector_service = WorkspaceConnectorService(search_service, files_service)
    secret_scan_service = SecretScanService(
        files_service.config,
        store,
        config.rg_bin,
        config.max_grep_results,
        fs_runner=runner,
    )
    if shell_service is None:
        shell_service = ShellService(config, store)
    executor_config = shell_service.config
    if agent_bridge_service is None:
        agent_bridge_service = ExecutorAgentBridgeService(
            executor_config, store
        )
    if browser_service is None:
        browser_service = BrowserService(executor_config, store)
    if gui_service is None:
        gui_service = build_gui_service(executor_config, store)

    async def search_handler(args: dict[str, Any]) -> Any:
        max_results = args.get("max_results")
        return await search_service.search(
            str(args["session_id"]),
            str(args["pattern"]),
            cast(SearchPaths, args.get("paths")),
            bool(args.get("regex", True)),
            bool(args.get("case_sensitive", True)),
            int(max_results) if max_results is not None else None,
            int(args.get("skip") or 0),
            bool(args.get("gitignore", True)),
        )

    async def glob_search_handler(args: dict[str, Any]) -> Any:
        return await search_service.glob_search(
            str(args["session_id"]),
            str(args["pattern"]),
            str(args.get("cwd") or "."),
            int(args.get("max_results") or 500),
        )

    async def tree_view_handler(args: dict[str, Any]) -> Any:
        return await search_service.tree_view(
            str(args["session_id"]),
            str(args.get("cwd") or "."),
            int(args.get("depth") or 3),
            int(args.get("max_entries") or 500),
        )

    async def list_files_handler(args: dict[str, Any]) -> Any:
        return await files_service.list_files(
            str(args["session_id"]),
            str(args.get("path") or "."),
            bool(args.get("recursive", False)),
            int(args.get("max_entries") or 500),
        )

    async def write_file_handler(args: dict[str, Any]) -> Any:
        expected_sha256 = args.get("expected_sha256")
        return await files_service.write_file(
            str(args["session_id"]),
            str(args["path"]),
            str(args.get("content") or ""),
            bool(args.get("overwrite", True)),
            None if expected_sha256 is None else str(expected_sha256),
        )

    async def edit_lines_handler(args: dict[str, Any]) -> Any:
        snapshot_id = args.get("snapshot_id")
        return await files_service.edit_lines(
            str(args["session_id"]),
            str(args["path"]),
            int(args["start_line"]),
            int(args["end_line"]),
            str(args.get("replacement") or ""),
            None if snapshot_id is None else str(snapshot_id),
        )

    async def hashline_edit_handler(args: dict[str, Any]) -> Any:
        return await files_service.hashline_edit(
            str(args["session_id"]), str(args["input"])
        )

    async def apply_patch_handler(args: dict[str, Any]) -> Any:
        from .patch import apply_patch_execute

        return await apply_patch_execute(
            executor_config,
            store,
            str(args["patch"]),
            str(args.get("cwd") or "."),
            str(args["session_id"]),
        )

    async def delete_file_handler(args: dict[str, Any]) -> Any:
        return await files_service.delete_file_or_dir(
            str(args["session_id"]),
            str(args["path"]),
            bool(args.get("recursive", False)),
        )

    async def read_handler(args: dict[str, Any]) -> Any:
        return await files_service.read(
            str(args["session_id"]), str(args["path"])
        )

    async def workspace_search_handler(args: dict[str, Any]) -> Any:
        return await connector_service.search(
            str(args["session_id"]), str(args["query"])
        )

    async def workspace_fetch_handler(args: dict[str, Any]) -> Any:
        return await connector_service.fetch(
            str(args["session_id"]), str(args["id"])
        )

    async def secret_scan_handler(args: dict[str, Any]) -> Any:
        return await secret_scan_service.scan(
            str(args["session_id"]),
            str(args.get("cwd") or "."),
            None if args.get("glob") is None else str(args["glob"]),
            int(args.get("max_results") or 200),
        )

    async def dashboard_handler(args: dict[str, Any]) -> Any:
        del args
        return await asyncio.to_thread(dashboard_snapshot, config)

    async def list_agent_skills_handler(args: dict[str, Any]) -> Any:
        from .agent import list_agent_skills_execute

        return await asyncio.to_thread(
            list_agent_skills_execute,
            executor_config,
            store,
            str(args["session_id"]),
        )

    async def activate_agent_skill_handler(args: dict[str, Any]) -> Any:
        from .agent import activate_agent_skill_execute

        return await asyncio.to_thread(
            activate_agent_skill_execute,
            executor_config,
            store,
            str(args["name"]),
            str(args["session_id"]),
        )

    async def read_agent_skill_file_handler(args: dict[str, Any]) -> Any:
        from .agent import read_agent_skill_file_execute

        return await asyncio.to_thread(
            read_agent_skill_file_execute,
            executor_config,
            store,
            str(args["name"]),
            str(args["path"]),
            str(args["session_id"]),
        )

    async def agent_mcp_list_servers_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await asyncio.to_thread(
                agent_bridge_service.list_servers,
                session_id,
                probe_mcp_tools=bool(args.get("probe_mcp_tools", True)),
            )

    async def agent_mcp_list_tools_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await asyncio.to_thread(
                agent_bridge_service.list_tools,
                session_id,
                None if args.get("server") is None else str(args["server"]),
            )

    async def agent_mcp_manage_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await asyncio.to_thread(
                agent_bridge_service.manage,
                session_id,
                str(args["action"]),
                args.get("name"),
                args.get("config"),
            )

    async def agent_skill_manage_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await asyncio.to_thread(
                agent_bridge_service.manage_skill,
                session_id,
                str(args["action"]),
                args.get("name"),
                args.get("content"),
                args.get("expected_revision"),
            )

    async def agent_mcp_call_tool_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await agent_bridge_service.call_tool(
                session_id,
                str(args["server"]),
                str(args["tool"]),
                dict(args.get("args") or {}),
            )

    async def view_image_handler(args: dict[str, Any]) -> Any:
        from .image import view_image_execute

        return await view_image_execute(
            executor_config,
            store,
            str(args["path"]),
            str(args["session_id"]),
        )

    async def bash_handler(args: dict[str, Any]) -> Any:
        return await shell_service.bash(args)

    async def run_python_code_handler(args: dict[str, Any]) -> Any:
        return await shell_service.run_python_code(args)

    async def start_persistent_shell_handler(args: dict[str, Any]) -> Any:
        return await shell_service.start(args)

    async def send_persistent_shell_input_handler(args: dict[str, Any]) -> Any:
        return await shell_service.send(args)

    async def resize_persistent_shell_handler(args: dict[str, Any]) -> Any:
        return await shell_service.resize(args)

    async def read_persistent_shell_output_handler(args: dict[str, Any]) -> Any:
        return await shell_service.read(args)

    async def kill_persistent_shell_handler(args: dict[str, Any]) -> Any:
        return await shell_service.kill(args)

    async def list_persistent_shells_handler(args: dict[str, Any]) -> Any:
        return await shell_service.list(args)

    async def job_handler(args: dict[str, Any]) -> Any:
        return await shell_service.jobs.execute(args)

    async def browser_run_script_handler(args: dict[str, Any]) -> Any:
        if not await asyncio.to_thread(browser_capability_available):
            raise BrowserUnavailableError(
                "Playwright Chromium is unavailable on the bound executor"
            )
        return await shell_service.run_python_code(
            {
                "session_id": args["session_id"],
                "code": args["script"],
                "cwd": ".",
                "timeout_s": args.get("timeout_s", 60),
                "max_output_bytes": args.get("max_output_bytes"),
                "python_executable": sys.executable,
            }
        )

    async def browser_session_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await browser_service.manage(
                session_id,
                action=str(args["action"]),
                browser_session_id=(
                    None
                    if args.get("browser_session_id") is None
                    else str(args["browser_session_id"])
                ),
                url=None if args.get("url") is None else str(args["url"]),
                headless=bool(args.get("headless", True)),
                width=int(args.get("width", 1440)),
                height=int(args.get("height", 1000)),
                wait_until=str(args.get("wait_until") or "domcontentloaded"),
                profile_id=(
                    None
                    if args.get("profile_id") is None
                    else str(args["profile_id"])
                ),
                storage_state_path=(
                    None
                    if args.get("storage_state_path") is None
                    else str(args["storage_state_path"])
                ),
                save_storage_state_path=(
                    None
                    if args.get("save_storage_state_path") is None
                    else str(args["save_storage_state_path"])
                ),
            )

    async def browser_snapshot_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await browser_service.snapshot(
                session_id,
                str(args["browser_session_id"]),
                page_id=None
                if args.get("page_id") is None
                else str(args["page_id"]),
                include_text=bool(args.get("include_text", True)),
                max_text_chars=int(args.get("max_text_chars", 100_000)),
                max_elements=int(args.get("max_elements", 100)),
                screenshot=bool(args.get("screenshot", True)),
                screenshot_path=(
                    None
                    if args.get("screenshot_path") is None
                    else str(args["screenshot_path"])
                ),
                full_page=bool(args.get("full_page", False)),
            )

    async def browser_act_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await browser_service.act(
                session_id,
                str(args["browser_session_id"]),
                list(args["actions"]),
                page_id=None
                if args.get("page_id") is None
                else str(args["page_id"]),
                timeout_ms=int(args.get("timeout_ms", 30_000)),
            )

    async def gui_list_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await gui_service.list_windows(session_id)

    async def gui_state_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await gui_service.snapshot(
                session_id,
                str(args["window_id"]),
                screenshot=bool(args.get("screenshot", True)),
                include_elements=bool(args.get("include_elements", True)),
                max_elements=int(args.get("max_elements", 300)),
                max_depth=int(args.get("max_depth", 12)),
            )

    async def gui_action_handler(args: dict[str, Any]) -> Any:
        session_id = str(args["session_id"])
        async with session_lifecycle_lock(session_id):
            return await gui_service.act(
                session_id,
                str(args["window_id"]),
                str(args["state_id"]),
                list(args["actions"]),
            )

    return build_executor_dispatcher(
        handler_overrides={
            "search": search_handler,
            "glob_search": glob_search_handler,
            "tree_view": tree_view_handler,
            "list_files": list_files_handler,
            "write_file": write_file_handler,
            "edit_lines": edit_lines_handler,
            "hashline_edit": hashline_edit_handler,
            "apply_patch": apply_patch_handler,
            "delete_file_or_dir": delete_file_handler,
            "read": read_handler,
            "workspace_search": workspace_search_handler,
            "fetch": workspace_fetch_handler,
            "secret_scan": secret_scan_handler,
            "dashboard_snapshot": dashboard_handler,
            "view_image": view_image_handler,
            "list_agent_skills": list_agent_skills_handler,
            "activate_agent_skill": activate_agent_skill_handler,
            "read_agent_skill_file": read_agent_skill_file_handler,
            "agent_mcp.list_servers": agent_mcp_list_servers_handler,
            "agent_mcp.list_tools": agent_mcp_list_tools_handler,
            "agent_mcp.manage": agent_mcp_manage_handler,
            "agent_skill.manage": agent_skill_manage_handler,
            "agent_mcp.call_tool": agent_mcp_call_tool_handler,
            "bash": bash_handler,
            "run_python_code": run_python_code_handler,
            "start_persistent_shell": start_persistent_shell_handler,
            "send_persistent_shell_input": send_persistent_shell_input_handler,
            "resize_persistent_shell": resize_persistent_shell_handler,
            "read_persistent_shell_output": read_persistent_shell_output_handler,
            "kill_persistent_shell": kill_persistent_shell_handler,
            "list_persistent_shells": list_persistent_shells_handler,
            "job": job_handler,
            "browser_session": browser_session_handler,
            "browser_snapshot": browser_snapshot_handler,
            "browser_act": browser_act_handler,
            "browser_run_script": browser_run_script_handler,
            "gui_list": gui_list_handler,
            "gui_state": gui_state_handler,
            "gui_action": gui_action_handler,
            **build_transfer_handlers(executor_config, store),
        }
    )
