"""Per-runtime state helpers for the Hosted Chat Control plugin."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import cast

from workgate_control.control.runtime import ControlRuntime

from .generations.generation_supervisor import GenerationSupervisor

HOSTED_CHAT_PLUGIN_NAME = "hosted_chat"


@dataclass
class HostedChatPluginState:
    """Per-runtime state owned by the Hosted Chat Control plugin."""

    generation_supervisor: GenerationSupervisor = field(
        default_factory=GenerationSupervisor
    )
    model_refresh_task: asyncio.Task[None] | None = None
    checkpoint_maintenance_task: asyncio.Task[None] | None = None
    event_retention_task: asyncio.Task[None] | None = None
    started: bool = False


def hosted_chat_state(runtime: ControlRuntime) -> HostedChatPluginState:
    """Return or lazily initialize Hosted Chat plugin state on a ControlRuntime."""
    existing = runtime.plugin_state.get(HOSTED_CHAT_PLUGIN_NAME)
    if isinstance(existing, HostedChatPluginState):
        return existing
    state = HostedChatPluginState()
    runtime.plugin_state[HOSTED_CHAT_PLUGIN_NAME] = state
    return state


def generation_supervisor(runtime: ControlRuntime) -> GenerationSupervisor:
    """Return the GenerationSupervisor owned by the Hosted Chat plugin."""
    fallback = getattr(runtime, "generation_supervisor", None)
    if fallback is not None:
        return cast(GenerationSupervisor, fallback)
    return hosted_chat_state(runtime).generation_supervisor


def configure_generation_cleanup(
    runtime: ControlRuntime, cleanup: Callable[[], Awaitable[None]]
) -> None:
    """Configure background cleanup on the Hosted Chat generation supervisor."""
    state = hosted_chat_state(runtime)
    state.generation_supervisor.configure_cleanup(cleanup)
    if state.started:
        state.generation_supervisor.start_cleanup()
