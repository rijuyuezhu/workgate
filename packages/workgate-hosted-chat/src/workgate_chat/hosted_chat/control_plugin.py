"""ControlPlugin implementation for Workgate Hosted Chat."""

import asyncio
import logging
from contextlib import suppress

from starlette.routing import BaseRoute

from workgate_control.control.plugins import PluginRoutes
from workgate_control.control.runtime import ControlRuntime
from workgate_core.config.control import ControlConfig

from .generations.generation_event_retention import (
    serve_generation_event_retention,
)
from .graph.checkpoints import (
    migrate_legacy_checkpoint_database,
    serve_checkpoint_maintenance,
)
from .http import hosted_chat_generation_routes
from .http.action_oauth import hosted_chat_action_oauth_routes
from .http.actions import hosted_chat_action_routes
from .http.agents import hosted_chat_agent_routes
from .http.artifacts import hosted_chat_artifact_routes
from .http.attachments import hosted_chat_attachment_routes
from .http.events import hosted_chat_event_routes
from .http.memory import hosted_chat_memory_routes
from .http.policy import hosted_chat_policy_routes
from .http.providers import hosted_chat_provider_routes
from .http.schedules import hosted_chat_schedule_routes
from .http.skills import hosted_chat_skill_routes
from .http.workspace import hosted_chat_workspace_routes
from .http.workspace_assets import workspace_asset_routes
from .plugin_state import HOSTED_CHAT_PLUGIN_NAME, hosted_chat_state
from .provider_plugins import flows as plugin_flows
from .provider_plugins import packages as plugin_packages
from .providers.model_discovery import (
    REFRESH_INTERVAL,
    refresh_model_channels,
)
from .providers.provider_profiles import ProviderRepository
from .storage.credential_cipher import CredentialCipher
from .storage.database import DB_NAME, SQLiteDatabase

logger = logging.getLogger(__name__)


async def _run_model_refresh(runtime: ControlRuntime) -> None:
    while True:
        try:
            # An enabled but unused Chat must not create its database.
            if (runtime.config.state_dir / "hosted-chat" / DB_NAME).is_file():
                database = SQLiteDatabase(runtime.config.state_dir)
                await refresh_model_channels(
                    ProviderRepository(database, CredentialCipher(database))
                )
        except Exception as error:
            # Network or storage failures must neither leak keys nor stop Control.
            logger.warning(
                "Chat model refresh failed: %s", type(error).__name__
            )
        await asyncio.sleep(REFRESH_INTERVAL)


class HostedChatControlPlugin:
    """Optional Control plugin providing Hosted Chat routes and background tasks."""

    name: str = HOSTED_CHAT_PLUGIN_NAME

    def is_enabled(self, config: ControlConfig) -> bool:
        return config.ui_enabled and config.hosted_chat_enabled

    def register_routes(self, runtime: ControlRuntime) -> PluginRoutes:
        protected: list[BaseRoute] = []
        public: list[BaseRoute] = []
        protected.extend(hosted_chat_generation_routes(runtime))
        protected.extend(hosted_chat_workspace_routes(runtime))
        protected.extend(hosted_chat_action_routes(runtime))
        action_protected, action_public = hosted_chat_action_oauth_routes(
            runtime
        )
        protected.extend(action_protected)
        public.extend(action_public)
        protected.extend(hosted_chat_agent_routes(runtime))
        protected.extend(hosted_chat_attachment_routes(runtime))
        protected.extend(hosted_chat_artifact_routes(runtime))
        protected.extend(hosted_chat_memory_routes(runtime))
        protected.extend(hosted_chat_policy_routes(runtime))
        protected.extend(hosted_chat_provider_routes(runtime))
        protected.extend(hosted_chat_schedule_routes(runtime))
        protected.extend(hosted_chat_skill_routes(runtime))
        event_admin, event_ingress = hosted_chat_event_routes(runtime)
        protected.extend(event_admin)
        public.extend(event_ingress)
        public.extend(workspace_asset_routes(runtime.config.ui_path))
        return PluginRoutes(protected=protected, public=public)

    async def start(self, runtime: ControlRuntime) -> None:
        state = hosted_chat_state(runtime)
        state.started = True
        state.generation_supervisor.start_cleanup()
        if (runtime.config.state_dir / "hosted-chat" / DB_NAME).is_file():
            await asyncio.to_thread(
                migrate_legacy_checkpoint_database,
                SQLiteDatabase(runtime.config.state_dir),
            )
        state.model_refresh_task = asyncio.create_task(
            _run_model_refresh(runtime), name="workgate-chat-model-refresh"
        )
        state.checkpoint_maintenance_task = asyncio.create_task(
            serve_checkpoint_maintenance(runtime.config.state_dir),
            name="workgate-chat-checkpoint-maintenance",
        )
        state.event_retention_task = asyncio.create_task(
            serve_generation_event_retention(runtime.config.state_dir),
            name="workgate-chat-event-retention",
        )
        with suppress(OSError):
            plugin_packages.cleanup(runtime.config.state_dir)

    async def aclose(self, runtime: ControlRuntime) -> None:
        state = hosted_chat_state(runtime)
        state.started = False
        for attr in (
            "event_retention_task",
            "checkpoint_maintenance_task",
            "model_refresh_task",
        ):
            task = getattr(state, attr)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                setattr(state, attr, None)
        with suppress(BaseException):
            await plugin_flows.shutdown()
        await state.generation_supervisor.aclose()
