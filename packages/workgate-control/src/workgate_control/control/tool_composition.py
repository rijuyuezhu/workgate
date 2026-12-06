"""Control-side tool catalog composition without machine implementation imports."""

from workgate_core.config.control import ControlConfig
from workgate_core.tools.catalog import ToolCatalog, build_tool_catalog

from .agent_bridge import ControlAgentBridgeService
from .audit import ControlAuditService
from .executors import ControlExecutorFleetService
from .jobs import ControlJobService
from .sessions import ControlSessionCoordinator
from .task_state import ControlTaskService
from .tool_routing import ControlToolRouter, route_control_registry
from .transfers.downloads import ControlDownloadService
from .transfers.session_copy import ControlSessionCopyService


def build_control_tool_catalog(
    settings: ControlConfig,
    sessions: ControlSessionCoordinator,
    session_copy: ControlSessionCopyService,
    jobs: ControlJobService,
    downloads: ControlDownloadService,
    executors: ControlExecutorFleetService,
    tasks: ControlTaskService,
    audit: ControlAuditService,
    agent_bridge: ControlAgentBridgeService,
) -> ToolCatalog:
    """Build public metadata locally while routing machine calls through executors."""
    catalog = build_tool_catalog(settings)
    router = ControlToolRouter(
        sessions,
        session_copy,
        jobs,
        downloads,
        executors,
        tasks,
        audit,
        agent_bridge,
    )
    return ToolCatalog(
        tuple(
            route_control_registry(registry, router)
            for registry in catalog.registries
        )
    )
