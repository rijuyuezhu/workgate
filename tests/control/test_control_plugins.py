"""Tests for the Control plugin SPI discovery, lifecycle, and route mounting."""

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from workgate_control.control import plugins as control_plugins
from workgate_control.control.http.shared_routes import control_http_routes
from workgate_control.control.plugins import (
    PLUGIN_ENTRY_POINT_GROUP,
    PluginRoutes,
    discover_control_plugins,
)
from workgate_control.control.runtime import (
    ControlRuntime,
    build_control_runtime,
)
from workgate_core.config.control import ControlConfig
from workgate_core.config.settings import Settings


async def _ok(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


@dataclass
class _StubPlugin:
    name: str
    enabled: bool = True
    fail_on_start: bool = False
    events: list[str] | None = None

    def is_enabled(self, config: ControlConfig) -> bool:
        _ = config
        return self.enabled

    def register_routes(self, runtime: ControlRuntime) -> PluginRoutes:
        _ = runtime
        return PluginRoutes(
            protected=(Route(f"/_plugin/{self.name}/private", _ok),),
            public=(Route(f"/_plugin/{self.name}/public", _ok),),
        )

    async def start(self, runtime: ControlRuntime) -> None:
        if self.events is not None:
            self.events.append(f"start:{self.name}")
        if self.fail_on_start:
            raise RuntimeError(f"boom:{self.name}")
        runtime.plugin_state[self.name] = "started"

    async def aclose(self, runtime: ControlRuntime) -> None:
        if self.events is not None:
            self.events.append(f"close:{self.name}")
        runtime.plugin_state[self.name] = "closed"


def test_discover_control_plugins_loads_sorted_factories_and_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = _StubPlugin(name="beta")

    def make_alpha() -> _StubPlugin:
        return _StubPlugin(name="alpha")

    entries = [
        SimpleNamespace(name="beta", load=lambda: instance),
        SimpleNamespace(name="alpha", load=lambda: make_alpha),
    ]

    def fake_entry_points(*, group: str):
        assert group == PLUGIN_ENTRY_POINT_GROUP
        return entries

    monkeypatch.setattr(
        control_plugins.importlib_metadata, "entry_points", fake_entry_points
    )

    discovered = discover_control_plugins()
    assert [plugin.name for plugin in discovered] == ["alpha", "beta"]
    assert discovered[1] is instance


async def test_control_runtime_starts_and_closes_only_enabled_plugins(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    alpha = _StubPlugin(name="alpha", enabled=True, events=events)
    disabled = _StubPlugin(name="disabled", enabled=False, events=events)
    beta = _StubPlugin(name="beta", enabled=True, events=events)

    settings = Settings(
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
        ui_enabled=False,
        hosted_chat_enabled=False,
    )
    runtime = build_control_runtime(settings, plugins=(alpha, disabled, beta))

    async with runtime.lifespan():
        assert [p.name for p in runtime.active_plugins()] == ["alpha", "beta"]
        assert runtime.plugin_state == {"alpha": "started", "beta": "started"}

    assert events == [
        "start:alpha",
        "start:beta",
        "close:beta",
        "close:alpha",
    ]
    assert runtime.plugin_state == {"alpha": "closed", "beta": "closed"}


async def test_control_runtime_rolls_back_started_plugins_on_start_failure(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    alpha = _StubPlugin(name="alpha", enabled=True, events=events)
    failing = _StubPlugin(
        name="failing", enabled=True, fail_on_start=True, events=events
    )

    settings = Settings(
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
        ui_enabled=False,
        hosted_chat_enabled=False,
    )
    runtime = build_control_runtime(settings, plugins=(alpha, failing))

    with pytest.raises(RuntimeError, match="boom:failing"):
        await runtime.start()

    assert events == ["start:alpha", "start:failing", "close:alpha"]


def test_shared_routes_mounts_enabled_plugin_protected_and_public_routes(
    tmp_path: Path,
) -> None:
    alpha = _StubPlugin(name="alpha", enabled=True)
    disabled = _StubPlugin(name="disabled", enabled=False)

    settings = Settings(
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
        ui_enabled=False,
        hosted_chat_enabled=False,
    )
    runtime = build_control_runtime(settings, plugins=(alpha, disabled))

    _core, ui_routes, public_routes = control_http_routes(
        runtime.config, runtime
    )
    ui_paths = {getattr(route, "path", None) for route in ui_routes}
    public_paths = {getattr(route, "path", None) for route in public_routes}

    assert "/_plugin/alpha/private" in ui_paths
    assert "/_plugin/alpha/public" in ui_paths
    assert "/_plugin/alpha/public" in public_paths
    assert "/_plugin/alpha/private" not in public_paths
    assert "/_plugin/disabled/private" not in ui_paths
    assert "/_plugin/disabled/public" not in public_paths
