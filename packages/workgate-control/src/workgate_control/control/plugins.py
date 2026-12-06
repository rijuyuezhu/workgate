"""Extension SPI for optional Control plane plugins."""

from collections.abc import Sequence
from dataclasses import dataclass
from importlib import metadata as importlib_metadata
from typing import Any, Protocol

from starlette.routing import BaseRoute

from workgate_core.config.control import ControlConfig

PLUGIN_ENTRY_POINT_GROUP = "workgate.control_plugins"


@dataclass(frozen=True)
class PluginRoutes:
    """HTTP routes contributed by a Control plugin."""

    protected: Sequence[BaseRoute] = ()
    """Routes requiring normal WebUI/admin authentication."""
    public: Sequence[BaseRoute] = ()
    """Routes exempt from Control OAuth/session auth (for example OAuth callbacks or public assets)."""


class ControlPlugin(Protocol):
    """Lifecycle and route extension contract for optional Control plugins."""

    name: str

    def is_enabled(self, config: ControlConfig) -> bool:
        """Return whether this plugin should activate for the given Control config."""
        ...

    def register_routes(self, runtime: Any) -> PluginRoutes:
        """Return protected and public HTTP routes contributed by this plugin."""
        ...

    async def start(self, runtime: Any) -> None:
        """Start plugin-owned background tasks or resources after Control starts."""
        ...

    async def aclose(self, runtime: Any) -> None:
        """Stop plugin-owned background tasks and release resources before Control closes."""
        ...


def discover_control_plugins() -> tuple[ControlPlugin, ...]:
    """Discover installed Control plugins registered via entry points in stable order."""
    entries = sorted(
        importlib_metadata.entry_points(group=PLUGIN_ENTRY_POINT_GROUP),
        key=lambda entry: entry.name,
    )
    plugins: list[ControlPlugin] = []
    for entry in entries:
        loaded: Any = entry.load()
        plugin: Any = loaded() if callable(loaded) else loaded
        plugins.append(plugin)
    return tuple(plugins)
