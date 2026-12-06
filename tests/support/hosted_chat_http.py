"""Shared isolated Control HTTP fixtures for Hosted Chat transport tests."""

from typing import Literal

from workgate_chat.hosted_chat.control_plugin import HostedChatControlPlugin
from workgate_chat.hosted_chat.providers.provider_profiles import (
    ProviderRepository,
)
from workgate_chat.hosted_chat.storage.credential_cipher import CredentialCipher
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_control.control.runtime import build_control_runtime
from workgate_core.config.settings import Settings


def runtime_for(
    tmp_path,
    *,
    enabled=True,
    auth_mode: Literal["none", "oauth"] = "none",
    ui_enabled=True,
    base_url=None,
):
    return build_control_runtime(
        Settings(
            default_workdir=tmp_path,
            state_dir=tmp_path / ".state",
            auth_mode=auth_mode,
            auth_bypass_localhost=False,
            hosted_chat_enabled=enabled,
            ui_enabled=ui_enabled,
            base_url=base_url,
            agent_bridge_enabled=False,
        ),
        plugins=(HostedChatControlPlugin(),),
    )


def provider(runtime):
    db = SQLiteDatabase(runtime.config.state_dir)
    ProviderRepository(db, CredentialCipher(db)).save(
        {
            "name": "test-provider",
            "provider": "openai",
            "models": ["test-model"],
            "base_url": "https://models.invalid/v1",
            "api_key": "test-secret",
        }
    )
    return db
