"""Tests for virtual channel CRUD, DAG validation, sampling, and provider dispatch."""

from pathlib import Path

import pytest

from workgate_chat.hosted_chat.providers.provider_profiles import (
    ChannelConflict,
    ProviderRepository,
)
from workgate_chat.hosted_chat.providers.providers import (
    bind_model_session,
    provider_config,
    stream_model,
)
from workgate_chat.hosted_chat.providers.sampling import (
    validate_channel_sampling,
)
from workgate_chat.hosted_chat.storage.credential_cipher import CredentialCipher
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.subagents.virtual_channels import (
    reset_virtual_state,
)


def _repo(tmp_path: Path) -> ProviderRepository:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    return ProviderRepository(db, CredentialCipher(db))


def test_virtual_channel_crud_dag_validation_and_delete_protection(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    repo.save(
        {
            "name": "primary-oa",
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-primary",
            "models": ["gpt-5"],
            "model_contexts": {"gpt-5": 128000},
        }
    )
    repo.save(
        {
            "name": "backup-anth",
            "provider": "anthropic",
            "base_url": "https://api.anthropic.com/v1",
            "api_key": "sk-anth",
            "models": ["claude-sonnet"],
            "model_contexts": {"claude-sonnet": 64000},
        }
    )

    public = repo.save(
        {
            "name": "smart-pool",
            "provider": "virtual",
            "strategy": "priority",
            "session_affinity": True,
            "routes": {
                "auto": [
                    {"channel": "primary-oa", "model": "gpt-5", "weight": 2},
                    {
                        "channel": "backup-anth",
                        "model": "claude-sonnet",
                        "weight": 1,
                    },
                ]
            },
            "model_sampling": {"auto": {"temperature": 0.7}},
        }
    )
    pool = next(p for p in public["providers"] if p.get("name") == "smart-pool")
    assert pool["provider"] == "virtual"
    assert pool["configured"] is True
    assert pool["strategy"] == "priority"
    assert pool["model_contexts"] == {"auto": 64000}

    # Anthropic member clamps temperature to <= 1
    with pytest.raises(ValueError, match="temperature"):
        validate_channel_sampling(
            {"temperature": 1.5},
            "smart-pool",
            "auto",
            profile=lambda ch: repo.profile(ch, effective=False),
        )
    assert validate_channel_sampling(
        {"temperature": 0.8},
        "smart-pool",
        "auto",
        profile=lambda ch: repo.profile(ch, effective=False),
    ) == {"temperature": 0.8}

    # Referenced physical channel cannot be deleted without force
    with pytest.raises(ChannelConflict, match="virtual model channels"):
        repo.delete(name="primary-oa")

    # Self-recursive virtual channel is rejected
    with pytest.raises(ValueError, match="Recursive"):
        repo.save(
            {
                "name": "smart-pool",
                "provider": "virtual",
                "routes": {
                    "auto": [{"channel": "smart-pool", "model": "auto"}]
                },
            }
        )


@pytest.mark.asyncio
async def test_virtual_provider_config_and_stream_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_virtual_state()
    repo = _repo(tmp_path)
    repo.save(
        {
            "name": "oa-1",
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-1",
            "models": ["gpt-5"],
        }
    )
    repo.save(
        {
            "name": "v-pool",
            "provider": "virtual",
            "routes": {"logical": [{"channel": "oa-1", "model": "gpt-5"}]},
        }
    )

    cfg = provider_config(repo, "v-pool", "logical")
    assert cfg.provider == "virtual"
    assert cfg.channel == "v-pool"
    assert cfg.model == "logical"
    cfg = bind_model_session(cfg, "conv-123")

    seen: list[tuple[str, str, str | None]] = []

    async def fake_stream_virtual(
        virtual_channel, model, messages, *, resolve_provider, **kwargs
    ):
        resolved = resolve_provider("oa-1", "gpt-5")
        seen.append((resolved.provider, resolved.model, resolved.session_id))
        yield "hello from virtual"

    monkeypatch.setattr(
        "workgate_chat.hosted_chat.providers.providers.stream_virtual",
        fake_stream_virtual,
    )
    chunks = [
        chunk
        async for chunk in stream_model(
            cfg, [{"role": "user", "content": "hi"}]
        )
    ]
    assert chunks == ["hello from virtual"]
    assert seen == [("openai", "gpt-5", "conv-123")]
