"""Control composition owner for long-lived server processes."""

import asyncio
import importlib.util
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from workgate.config.control import ControlConfig, resolve_control_config
from workgate.config.settings import Settings
from workgate.jobs.managed import (
    ManagedJobsRuntime,
    managed_jobs_last_activity_for_sessions,
    use_managed_jobs_runtime,
)
from workgate.oauth.core.state import OAuthState, build_oauth_state
from workgate.persistence import FileStateStore
from workgate.protocol.desktop import (
    DESKTOP_MAX_FRAME_BYTES,
    DESKTOP_MAX_STREAMS,
)
from workgate.tools.catalog import ToolCatalog

from ..ui.http.live_state import HumanUiRuntime, build_human_ui_runtime
from .agent_bridge import ControlAgentBridgeService
from .audit import ControlAuditService
from .executor_transport import ExecutorTransport
from .executors import ControlExecutorFleetService
from .jobs import ControlJobService
from .pairing import ExecutorPairingService
from .plugins import ControlPlugin, discover_control_plugins
from .sessions import ControlSessionCoordinator
from .state import ControlState
from .streams import ControlStreamHub
from .task_state import ControlTaskService
from .tool_composition import build_control_tool_catalog
from .transfers.downloads import ControlDownloadService
from .transfers.object_store_transfer import S3ObjectTransferService
from .transfers.payload_store import PayloadStore
from .transfers.peer_links import ControlPeerLinkService
from .transfers.session_copy import ControlSessionCopyService
from .transfers.transfer_gateway import ControlTransferGateway

if TYPE_CHECKING:
    from workgate.hosted_chat.generations.generation_supervisor import (
        GenerationSupervisor,
    )

logger = logging.getLogger(__name__)


def hosted_chat_installed() -> bool:
    """Return whether the optional workgate-hosted-chat package is available."""
    return importlib.util.find_spec("workgate.hosted_chat") is not None


async def refresh_model_channels(repository: object) -> object:
    """Lazily delegate Hosted Chat model-channel refresh when installed."""
    from workgate.hosted_chat.providers.model_discovery import (
        refresh_model_channels as _refresh_model_channels,
    )

    return await _refresh_model_channels(repository)  # type: ignore[arg-type]


@dataclass
class ControlRuntime:
    """Own the control process's composed services and lifecycle."""

    config: ControlConfig
    """Resolved control-owned authority."""
    state_store: FileStateStore
    """Control-private durable state owned by this runtime."""
    control_state: ControlState
    """Restart-critical durable control facts backed by the shared state store."""
    executor_transport: ExecutorTransport
    """Process-local ordinary RPC queues, presence, polls, and result waiters."""
    executor_pairing: ExecutorPairingService
    """Process-local device-code pairing attempts and transient credential delivery."""
    executor_fleet: ControlExecutorFleetService
    """Canonical executor discovery/admin composition over trust and live state."""
    session_coordinator: ControlSessionCoordinator
    """Control authority for execution-session lifecycle and executor routing."""
    session_copy_service: ControlSessionCopyService
    """Control orchestration for copies between existing execution sessions."""
    peer_links: ControlPeerLinkService
    """On-demand, short-lived and non-durable peer link evidence."""
    transfer_gateway: ControlTransferGateway
    """Process-local raw-byte capabilities bound to trusted executors."""
    download_service: ControlDownloadService
    """Control-owned public file-link snapshots sourced through executor RPC."""
    job_service: ControlJobService
    """Hybrid public job routing across executor resources and control-managed jobs."""
    task_service: ControlTaskService
    """Control-owned canonical task/progress/plan state with Todo compatibility."""
    audit_service: ControlAuditService
    """Control authority for canonical public audit history."""
    managed_jobs_runtime: ManagedJobsRuntime
    """Control-owned managed background-job tasks, handlers, and leases."""
    stream_hub: ControlStreamHub
    """Process-local terminal stream rendezvous and live relay state."""
    desktop_stream_hub: ControlStreamHub
    """Separate bounded Desktop WebSocket rendezvous, never a PTY stream."""
    human_ui_runtime: HumanUiRuntime
    """Control-owned WebUI connection admission state."""
    oauth_state: OAuthState
    """Control-owned dynamic-client and authorization-code live state."""
    tool_catalog: ToolCatalog
    """Control-owned public tool catalog."""
    agent_bridge: ControlAgentBridgeService
    """Shared MCP discovery and management authority for tools and WebUI."""
    plugins: tuple[ControlPlugin, ...] = field(
        default_factory=discover_control_plugins
    )
    """Optional Control plugins discovered via entry points or injected in tests."""
    plugin_state: dict[str, object] = field(
        default_factory=dict, init=False, repr=False
    )
    """Per-runtime state bag keyed by plugin name."""
    _started_plugins: list[ControlPlugin] = field(
        default_factory=list, init=False, repr=False
    )
    _generation_supervisor: GenerationSupervisor | None = field(
        default=None, init=False, repr=False
    )
    """Control-owned authenticated Hosted Chat drivers; idle until admitted."""
    _idle_sweep_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _model_refresh_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _checkpoint_maintenance_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _event_retention_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _started: bool = field(default=False, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _close_complete: bool = field(default=False, init=False, repr=False)

    def active_plugins(self) -> tuple[ControlPlugin, ...]:
        """Return plugins enabled for this runtime's Control configuration."""
        return tuple(
            plugin for plugin in self.plugins if plugin.is_enabled(self.config)
        )

    @property
    def generation_supervisor(self) -> GenerationSupervisor:
        """Lazily construct the Hosted Chat generation supervisor on demand."""
        if self._generation_supervisor is None:
            from workgate.hosted_chat.generations.generation_supervisor import (
                GenerationSupervisor,
            )

            self._generation_supervisor = GenerationSupervisor()
        return self._generation_supervisor

    def configure_generation_cleanup(
        self, cleanup: Callable[[], Awaitable[None]]
    ) -> None:
        """Configure cleanup from the HTTP composition without importing drivers."""
        self.generation_supervisor.configure_cleanup(cleanup)
        if self._started:
            self.generation_supervisor.start_cleanup()

    async def start(self) -> None:
        """Start services owned by this control runtime."""
        if self._closed:
            raise RuntimeError("ControlRuntime cannot be restarted after close")
        if self._started:
            return

        managed_jobs_started = False
        oauth_started = False
        human_ui_started = False
        executor_transport_started = False
        try:
            self.control_state.start()
            self.executor_transport.start()
            executor_transport_started = True
            await self.session_copy_service.reconcile_object_store_orphans()
            await self.managed_jobs_runtime.start()
            managed_jobs_started = True
            self.oauth_state.start()
            oauth_started = True
            await self.human_ui_runtime.start()
            human_ui_started = True
        except BaseException:
            if self._generation_supervisor is not None:
                with suppress(BaseException):
                    await self._generation_supervisor.aclose()
            with suppress(BaseException):
                await self.stream_hub.aclose()
            with suppress(BaseException):
                await self.desktop_stream_hub.aclose()
            if human_ui_started:
                with suppress(BaseException):
                    await self.human_ui_runtime.aclose()
            if oauth_started:
                with suppress(BaseException):
                    await self.oauth_state.aclose()
            if managed_jobs_started:
                with suppress(BaseException):
                    await self.managed_jobs_runtime.aclose()
            with suppress(BaseException):
                await self.session_copy_service.aclose()
            with suppress(BaseException):
                self.transfer_gateway.close()
            with suppress(BaseException):
                await self.executor_pairing.aclose()
            with suppress(BaseException):
                await self.session_coordinator.aclose()
            if executor_transport_started:
                with suppress(BaseException):
                    await self.executor_transport.aclose()
            with suppress(BaseException):
                self.control_state.close()
            self._closed = True
            raise

        self._started = True
        if self._generation_supervisor is not None:
            self._generation_supervisor.start_cleanup()
        if (
            self.config.ui_enabled
            and self.config.hosted_chat_enabled
            and hosted_chat_installed()
        ):
            from workgate.hosted_chat.generations.generation_event_retention import (
                serve_generation_event_retention,
            )
            from workgate.hosted_chat.graph.checkpoints import (
                migrate_legacy_checkpoint_database,
                serve_checkpoint_maintenance,
            )
            from workgate.hosted_chat.provider_plugins import (
                packages as plugin_packages,
            )
            from workgate.hosted_chat.storage.database import (
                DB_NAME,
                SQLiteDatabase,
            )

            if (self.config.state_dir / "hosted-chat" / DB_NAME).is_file():
                await asyncio.to_thread(
                    migrate_legacy_checkpoint_database,
                    SQLiteDatabase(self.config.state_dir),
                )
            self._model_refresh_task = asyncio.create_task(
                self._run_model_refresh(), name="workgate-chat-model-refresh"
            )
            self._checkpoint_maintenance_task = asyncio.create_task(
                serve_checkpoint_maintenance(self.config.state_dir),
                name="workgate-chat-checkpoint-maintenance",
            )
            self._event_retention_task = asyncio.create_task(
                serve_generation_event_retention(self.config.state_dir),
                name="workgate-chat-event-retention",
            )
            with suppress(OSError):
                plugin_packages.cleanup(self.config.state_dir)
        if (
            self.config.task_idle_block_after_s
            or self.config.agent_session_retention_s
        ):
            self._idle_sweep_task = asyncio.create_task(
                self._run_idle_sweep(), name="workgate-task-idle-sweep"
            )
        for plugin in self.active_plugins():
            try:
                await plugin.start(self)
            except BaseException:
                await self.aclose()
                raise
            self._started_plugins.append(plugin)

    async def _run_model_refresh(self) -> None:
        from workgate.hosted_chat.providers.model_discovery import (
            REFRESH_INTERVAL,
        )
        from workgate.hosted_chat.providers.provider_profiles import (
            ProviderRepository,
        )
        from workgate.hosted_chat.storage.credential_cipher import (
            CredentialCipher,
        )
        from workgate.hosted_chat.storage.database import (
            DB_NAME,
            SQLiteDatabase,
        )

        while True:
            try:
                # An enabled but unused Chat must not create its database.
                if (self.config.state_dir / "hosted-chat" / DB_NAME).is_file():
                    database = SQLiteDatabase(self.config.state_dir)
                    await refresh_model_channels(
                        ProviderRepository(database, CredentialCipher(database))
                    )
            except Exception as error:
                # Network or storage failures must neither leak keys nor stop Control.
                logger.warning(
                    "Chat model refresh failed: %s", type(error).__name__
                )
            await asyncio.sleep(REFRESH_INTERVAL)

    async def _run_idle_sweep(self) -> None:
        while True:
            if self.config.task_idle_block_after_s:
                sweep = asyncio.create_task(
                    self.task_service.sweep_idle_tasks()
                )
                try:
                    await asyncio.shield(sweep)
                except asyncio.CancelledError:
                    # asyncio.to_thread is not cancellable: finish the file-lock
                    # pass before ControlState and the Job store are closed.
                    try:
                        await sweep
                    except Exception:
                        logger.exception(
                            "Task idle sweep failed during shutdown"
                        )
                    raise
                except Exception:
                    logger.exception("Task idle sweep failed")
            if self.config.agent_session_retention_s:
                sweep = asyncio.create_task(
                    self.session_coordinator.reap_expired_sessions()
                )
                try:
                    await asyncio.shield(sweep)
                except asyncio.CancelledError:
                    # Finish any in-flight session termination before closing
                    # transport; otherwise it can remain stuck in terminating.
                    try:
                        await sweep
                    except Exception:
                        logger.exception(
                            "Session retention sweep failed during shutdown"
                        )
                    raise
                except Exception:
                    logger.exception("Session retention sweep failed")
            await asyncio.sleep(60 * 60)

    async def aclose(self) -> None:
        """Close every control-owned service; repeated close is harmless."""
        if self._close_complete:
            return
        self._closed = True
        errors: list[BaseException] = []

        if self._event_retention_task is not None:
            self._event_retention_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._event_retention_task
            self._event_retention_task = None

        if self._checkpoint_maintenance_task is not None:
            self._checkpoint_maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._checkpoint_maintenance_task
            self._checkpoint_maintenance_task = None

        if self._model_refresh_task is not None:
            self._model_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._model_refresh_task
            self._model_refresh_task = None
        if self.config.hosted_chat_enabled and hosted_chat_installed():
            from workgate.hosted_chat.provider_plugins import (
                flows as plugin_flows,
            )

            with suppress(BaseException):
                await plugin_flows.shutdown()

        if self._idle_sweep_task is not None:
            self._idle_sweep_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._idle_sweep_task
            self._idle_sweep_task = None

        async def close_async(close) -> None:
            try:
                await close()
            except BaseException as exc:
                errors.append(exc)

        for plugin in reversed(self._started_plugins):
            await close_async(lambda plugin=plugin: plugin.aclose(self))
        self._started_plugins.clear()
        if self._generation_supervisor is not None:
            await close_async(self._generation_supervisor.aclose)
        await close_async(self.managed_jobs_runtime.aclose)
        await close_async(self.stream_hub.aclose)
        await close_async(self.desktop_stream_hub.aclose)
        await close_async(self.human_ui_runtime.aclose)
        await close_async(self.oauth_state.aclose)
        await close_async(self.session_copy_service.aclose)
        await close_async(self.peer_links.aclose)
        try:
            self.transfer_gateway.close()
        except BaseException as exc:
            errors.append(exc)
        await close_async(self.executor_pairing.aclose)
        await close_async(self.session_coordinator.aclose)
        await close_async(self.executor_transport.aclose)
        try:
            self.control_state.close()
        except BaseException as exc:
            errors.append(exc)

        self._started = False
        if errors:
            raise errors[0]
        self._close_complete = True

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[ControlRuntime]:
        """Run the control ownership scope with deterministic cleanup."""
        try:
            await self.start()
            yield self
        finally:
            await self.aclose()


def build_control_runtime(
    settings: Settings,
    *,
    plugins: tuple[ControlPlugin, ...] | None = None,
) -> ControlRuntime:
    """Construct one control graph from one resolved role configuration."""
    config = resolve_control_config(settings)
    state_store = FileStateStore(lambda: config.state_dir)
    control_state = ControlState(state_store)
    executor_transport = ExecutorTransport(
        control_state,
        max_pending_commands=config.executor_max_pending_commands,
        executor_migration_url=config.executor_migration_url,
    )
    executor_pairing = ExecutorPairingService(
        control_state,
        executor_transport,
        verification_uri=config.resolved_base_url.rstrip("/") + "/pair",
        max_pending_attempts=config.executor_pairing_max_pending,
        ttl_s=config.executor_pairing_ttl_s,
    )
    managed_jobs_runtime = ManagedJobsRuntime(state_store, config)

    def last_job_activity(session_ids: tuple[str, ...]) -> float | None:
        with use_managed_jobs_runtime(managed_jobs_runtime):
            return managed_jobs_last_activity_for_sessions(session_ids)

    task_service = ControlTaskService(
        control_state, state_store, config, jobs_last_activity=last_job_activity
    )
    session_coordinator = ControlSessionCoordinator(
        control_state,
        executor_transport,
        max_agent_sessions=config.max_agent_sessions,
        agent_session_retention_s=config.agent_session_retention_s,
        task_session_admitter=task_service.admit_session_attachment,
        implicit_task_creator=task_service.create_for_session,
        implicit_task_discarder=task_service.discard_implicit_task,
        task_session_discarder=task_service.discard_failed_attachment,
    )
    executor_fleet = ControlExecutorFleetService(
        control_state,
        executor_transport,
        session_coordinator,
        executor_pairing,
        config,
    )
    transfer_gateway = ControlTransferGateway(
        executor_transport, PayloadStore(config.data_dir)
    )
    object_store = S3ObjectTransferService(
        state_store,
        bucket=config.transfer_object_store_bucket,
        prefix=config.transfer_object_store_prefix,
        region=config.transfer_object_store_region,
        endpoint_url=config.transfer_object_store_endpoint_url,
        presign_ttl_s=config.transfer_object_store_presign_ttl_s,
    )
    session_copy_service = ControlSessionCopyService(
        session_coordinator,
        executor_transport,
        state_store,
        config.data_dir,
        transfer_gateway=transfer_gateway,
        object_store=object_store,
        max_transfer_payload_bytes=config.max_transfer_payload_bytes,
        max_transfer_payload_store_bytes=config.max_transfer_payload_store_bytes,
    )

    async def authenticated_proof(executor_id: str, credential: str) -> None:
        await executor_pairing.complete_authenticated_proof(
            executor_id, credential
        )

    async def authenticated_hello(executor_id: str, credential: str) -> None:
        _ = credential
        await session_coordinator.reconcile_hello(executor_id)
        session_copy_service.schedule_reconcile_abandonments(
            executor_id=executor_id
        )

    executor_transport.set_authenticated_proof_callback(authenticated_proof)
    executor_transport.set_authenticated_hello_callback(authenticated_hello)
    download_service = ControlDownloadService(
        session_coordinator, executor_transport, config
    )
    job_service = ControlJobService(
        session_coordinator,
        managed_jobs_runtime,
        managed_retry_availability=session_copy_service.retry_require_available,
    )
    audit_service = ControlAuditService(task_service, control_state)
    session_coordinator.set_control_resource_hooks(
        auto_cleanup_blocked=job_service.auto_cleanup_blocked,
        before_terminate=job_service.stop_referencing_jobs,
    )
    managed_kind, managed_handler = (
        session_copy_service.managed_job_registration()
    )
    managed_jobs_runtime.register_handler(managed_kind, managed_handler)
    human_ui_runtime = build_human_ui_runtime()
    stream_hub = ControlStreamHub(
        max_streams=config.ui_terminal_max_connections,
        idle_timeout_s=config.ui_terminal_idle_timeout_s,
        reserve_slot=lambda: human_ui_runtime.terminal_connections.reserve(
            config.ui_terminal_max_connections
        ),
        release_slot=human_ui_runtime.terminal_connections.release,
    )
    desktop_stream_hub = ControlStreamHub(
        max_streams=DESKTOP_MAX_STREAMS,
        idle_timeout_s=120.0,
        max_frame_bytes=DESKTOP_MAX_FRAME_BYTES,
    )

    async def close_invalidated_executor_streams(executor_id: str) -> None:
        await stream_hub.close_executor(executor_id)
        await desktop_stream_hub.close_executor(executor_id)

    executor_transport.set_executor_invalidated_callback(
        close_invalidated_executor_streams
    )
    oauth_state = build_oauth_state(config.state_dir, state_store=state_store)
    agent_bridge = ControlAgentBridgeService(config, session_coordinator)
    return ControlRuntime(
        config=config,
        state_store=state_store,
        control_state=control_state,
        executor_transport=executor_transport,
        executor_pairing=executor_pairing,
        executor_fleet=executor_fleet,
        session_coordinator=session_coordinator,
        session_copy_service=session_copy_service,
        peer_links=ControlPeerLinkService(control_state, executor_transport),
        transfer_gateway=transfer_gateway,
        download_service=download_service,
        job_service=job_service,
        task_service=task_service,
        audit_service=audit_service,
        managed_jobs_runtime=managed_jobs_runtime,
        stream_hub=stream_hub,
        desktop_stream_hub=desktop_stream_hub,
        human_ui_runtime=human_ui_runtime,
        oauth_state=oauth_state,
        agent_bridge=agent_bridge,
        tool_catalog=build_control_tool_catalog(
            config,
            session_coordinator,
            session_copy_service,
            job_service,
            download_service,
            executor_fleet,
            task_service,
            audit_service,
            agent_bridge,
        ),
        plugins=discover_control_plugins() if plugins is None else plugins,
    )
