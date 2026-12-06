"""Ensure HostedChatControlPlugin is discoverable during hosted_chat tests even without --extra hosted-chat."""

import pytest

from workgate_chat.hosted_chat.control_plugin import (
    HOSTED_CHAT_PLUGIN_NAME,
    HostedChatControlPlugin,
)
from workgate_control.control import plugins as control_plugins
from workgate_control.control import runtime as control_runtime


@pytest.fixture(autouse=True)
def _register_hosted_chat_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    original = control_plugins.discover_control_plugins

    def discover_with_hosted_chat():
        discovered = original()
        if any(plugin.name == HOSTED_CHAT_PLUGIN_NAME for plugin in discovered):
            return discovered
        return (*discovered, HostedChatControlPlugin())

    monkeypatch.setattr(
        control_runtime, "discover_control_plugins", discover_with_hosted_chat
    )
