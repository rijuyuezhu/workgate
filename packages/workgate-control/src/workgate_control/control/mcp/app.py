"""Build and run the MCP server."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.routing import BaseRoute, Mount

from workgate_control.oauth.core.security import (
    validate_public_oauth_configuration,
)
from workgate_control.oauth.http.middleware import AuthMiddleware
from workgate_core.audit import audit
from workgate_core.config.control import ControlConfig, resolve_control_config
from workgate_core.config.settings import get_settings
from workgate_core.tools.catalog import ToolCatalog
from workgate_protocol.protocol.executor import EXECUTOR_TRANSFER_PREFIX

from ...ui.http.routes import ui_browser_session_authenticator
from ..execution_context import (
    ControlExecutionContextMiddleware,
    control_execution_context,
)
from ..http.request_limits import install_request_body_limit
from ..http.shared_routes import control_http_routes
from ..runtime import ControlRuntime, build_control_runtime
from ..server import run_uvicorn
from ..tool_timeouts import tool_timeout_s
from .composition import _control_state_store
from .composition import build_mcp as _compose_mcp
from .transport_security import transport_security_settings


def build_mcp(
    *,
    tool_catalog: ToolCatalog | None = None,
    runtime: ControlRuntime | None = None,
    own_runtime_lifespan: bool = False,
    audit_transport: str = "mcp",
) -> MCPServer:
    """Resolve bootstrap configuration, then compose the transport-free server."""
    if runtime is None and tool_catalog is None:
        runtime = build_control_runtime(get_settings())
    settings = (
        runtime.config
        if runtime is not None
        else resolve_control_config(get_settings())
    )
    return _compose_mcp(
        settings=settings,
        tool_catalog=tool_catalog,
        runtime=runtime,
        own_runtime_lifespan=own_runtime_lifespan,
        audit_transport=audit_transport,
    )


def _add_public_routes_to_mcp_http_app(
    mcp_app: Starlette,
    *,
    settings: ControlConfig | None = None,
    runtime: ControlRuntime | None = None,
) -> tuple[Starlette, list[BaseRoute]]:
    """Serve health/OAuth routes directly and send everything else to MCP."""
    active_settings = (
        settings
        if settings is not None
        else runtime.config
        if runtime is not None
        else resolve_control_config(get_settings())
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        if runtime is None:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
            return
        async with (
            runtime.lifespan(),
            mcp_app.router.lifespan_context(mcp_app),
        ):
            yield

    core_routes, ui_routes, public_routes = control_http_routes(
        active_settings, runtime
    )
    routes = [*core_routes, *ui_routes, Mount("/", app=mcp_app)]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.control_runtime = runtime
    return app, public_routes


def _build_authenticated_mcp_http_app(
    mcp_app: Starlette,
    *,
    settings: ControlConfig | None = None,
    runtime: ControlRuntime | None = None,
) -> Starlette:
    """Add resource limits and OAuth protection around the MCP HTTP app."""
    active_settings = (
        settings
        if settings is not None
        else runtime.config
        if runtime is not None
        else resolve_control_config(get_settings())
    )
    app, public_routes = _add_public_routes_to_mcp_http_app(
        mcp_app,
        settings=active_settings,
        runtime=runtime,
    )
    install_request_body_limit(
        app,
        max_bytes=active_settings.max_http_request_bytes,
        streaming_prefixes=(
            (EXECUTOR_TRANSFER_PREFIX,) if runtime is not None else ()
        ),
    )
    if active_settings.auth_mode != "none":
        app.add_middleware(
            AuthMiddleware,
            public_routes=public_routes,
            browser_auth=ui_browser_session_authenticator(),
        )
    state_store = _control_state_store(runtime, active_settings)
    app.add_middleware(
        ControlExecutionContextMiddleware,
        config=active_settings,
        state_store=state_store,
        oauth_state=None
        if runtime is None
        else getattr(runtime, "oauth_state", None),
        managed_jobs_runtime=(
            None
            if runtime is None
            else getattr(runtime, "managed_jobs_runtime", None)
        ),
    )
    return app


def build_mcp_http_app(
    mcp: MCPServer,
    *,
    runtime: ControlRuntime | None = None,
) -> Starlette:
    """Use the MCP SDK's HTTP app and add local public routes/auth."""
    active_runtime = runtime
    if active_runtime is None and not bool(
        getattr(mcp, "_workgate_runtime_lifespan_owned", False)
    ):
        active_runtime = cast(
            ControlRuntime | None, getattr(mcp, "_workgate_runtime", None)
        )
    settings = (
        active_runtime.config
        if active_runtime is not None
        else resolve_control_config(get_settings())
    )
    inner: Starlette = mcp.streamable_http_app(
        transport_security=transport_security_settings(settings),
        max_request_body_size=settings.max_http_request_bytes,
        session_idle_timeout=settings.mcp_session_idle_timeout_s,
        max_sessions=settings.mcp_max_sessions,
    )
    idle_timeout_s = settings.mcp_session_idle_timeout_s
    maximum_tool_watchdog_s = tool_timeout_s("bash", config=settings)
    if idle_timeout_s <= maximum_tool_watchdog_s:
        with control_execution_context(
            config=settings,
            state_store=_control_state_store(active_runtime, settings),
        ):
            audit(
                "mcp_session_idle_timeout_risk",
                idle_timeout_s=idle_timeout_s,
                maximum_tool_watchdog_s=maximum_tool_watchdog_s,
            )
    return _build_authenticated_mcp_http_app(
        inner,
        settings=settings,
        runtime=active_runtime,
    )


def run_mcp(
    *,
    runtime: ControlRuntime,
    tool_catalog: ToolCatalog | None = None,
) -> None:
    """Start MCP with one explicit control runtime owner over stdio or HTTP."""
    mode = runtime.config.mode
    if mode != "stdio":
        validate_public_oauth_configuration(runtime.config)
    mcp = build_mcp(
        tool_catalog=tool_catalog,
        runtime=runtime,
        own_runtime_lifespan=mode == "stdio",
    )

    if mode == "stdio":
        # stdio mode talks directly to the parent process; no HTTP app is needed.
        mcp.run(transport="stdio")
    else:
        app = build_mcp_http_app(mcp, runtime=runtime)
        run_uvicorn(app, config=runtime.config)
