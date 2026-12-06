"""Build executor protocol hello state."""

import platform

from workgate_core.config.executor import ExecutorConfig
from workgate_core.version import __version__
from workgate_protocol.protocol.executor import (
    EXECUTOR_CAPABILITY_BROWSER,
    EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION,
    EXECUTOR_CAPABILITY_GUI,
    EXECUTOR_CAPABILITY_SESSIONS,
    ExecutorHelloRequest,
    ExecutorRuntimeOwnership,
    ExecutorRuntimeSummary,
    JobInventorySummary,
    SessionInventorySummary,
    ShellInventorySummary,
    TrustedOverlay,
)

from .browser import browser_capability_available
from .gui import gui_capability_available
from .path import resolve_default_workdir


def build_executor_hello(
    config: ExecutorConfig,
    *,
    sessions: tuple[SessionInventorySummary, ...] = (),
    shells: tuple[ShellInventorySummary, ...] = (),
    jobs: tuple[JobInventorySummary, ...] = (),
    runtime_ownership: ExecutorRuntimeOwnership = ExecutorRuntimeOwnership.UNKNOWN,
    overlay: TrustedOverlay | None = None,
    connected_control_url: str | None = None,
    endpoint_migration_ready: bool = False,
) -> ExecutorHelloRequest:
    """Return one complete inventory of executor-owned resources."""
    return ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(
            workgate_version=__version__,
            platform=platform.system()[:128] or None,
            ownership=runtime_ownership,
        ),
        overlay=overlay,
        capabilities=(
            EXECUTOR_CAPABILITY_SESSIONS,
            *(
                (EXECUTOR_CAPABILITY_BROWSER,)
                if browser_capability_available()
                else ()
            ),
            *((EXECUTOR_CAPABILITY_GUI,) if gui_capability_available() else ()),
            *(
                (EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION,)
                if connected_control_url is not None
                else ()
            ),
        ),
        default_workdir=str(resolve_default_workdir(config.default_workdir)),
        sessions=sessions,
        shells=shells,
        jobs=jobs,
        connected_control_url=connected_control_url,
        endpoint_migration_ready=endpoint_migration_ready,
    )
