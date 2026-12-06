"""Tests for nested model context parsing (#496) and models.dev fallback (#498)."""

import httpx
import pytest

from workgate_chat.hosted_chat.providers import (
    model_discovery,
    model_metadata,
)


def test_context_limit_nested_and_precedence() -> None:
    # Full context wins over input-only fallback.
    assert (
        model_discovery._context_limit(
            "openai",
            {"limit": {"context": 200_000, "input": 128_000}},
        )
        == 200_000
    )
    assert (
        model_discovery._context_limit(
            "openai", {"top_provider": {"context_length": 131_072}}
        )
        == 131_072
    )
    assert (
        model_discovery._context_limit("openai", {"maxInputTokens": 64_000})
        == 64_000
    )
    assert (
        model_discovery._context_limit("openai", {"limits": {"input": 32_000}})
        == 32_000
    )
    assert (
        model_discovery._context_limit("google", {"inputTokenLimit": 1_000_000})
        == 1_000_000
    )
    # Output-only or malformed values stay unknown.
    assert (
        model_discovery._context_limit("openai", {"limit": {"output": 8192}})
        is None
    )
    assert (
        model_discovery._context_limit("openai", {"context_window": True})
        is None
    )


def test_provider_recognition_and_catalog_parsing() -> None:
    assert (
        model_metadata._provider("openai", "https://api.openai.com/v1")
        == "openai"
    )
    assert (
        model_metadata._provider("openai", "https://opencode.ai/zen/go/v1/")
        == "opencode-go"
    )
    # Private/unrecognized or non-HTTPS endpoints stay unknown.
    assert (
        model_metadata._provider("openai", "http://api.openai.com/v1") is None
    )
    assert (
        model_metadata._provider("openai", "https://private.corp.local/v1")
        is None
    )
    assert (
        model_metadata._provider("anthropic", "https://api.openai.com/v1")
        is None
    )

    parsed = model_metadata._parse_catalog(
        {
            "openai": {
                "models": {
                    "gpt-5": {"id": "gpt-5", "limit": {"context": 400_000}},
                    "bad": {"id": "other", "limit": {"context": 1000}},
                }
            }
        }
    )
    assert parsed == model_metadata.ModelCatalog(
        contexts={"openai": {"gpt-5": 400_000}}, outputs={}
    )

    with pytest.raises(ValueError):
        model_metadata._parse_catalog(["not-a-dict"])
    with pytest.raises(ValueError):
        model_metadata._parse_catalog({"unknown": {"models": {}}})


@pytest.mark.asyncio
async def test_fill_missing_contexts_caches_and_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = model_metadata._CatalogCache()
    monkeypatch.setattr(model_metadata, "_cache", cache)
    calls = 0

    async def ok_download() -> model_metadata.ModelCatalog:
        nonlocal calls
        calls += 1
        return model_metadata.ModelCatalog(
            contexts={"openai": {"gpt-5": 400_000, "gpt-4.1": 1_000_000}},
            outputs={"openai": {"gpt-5": 16_384}},
        )

    monkeypatch.setattr(model_metadata, "_download_catalog", ok_download)

    models: dict[str, int | None] = {
        "gpt-5": None,
        "gpt-4.1": 128_000,  # Existing upstream value must not be overwritten.
        "unknown-model": None,
    }
    outputs: dict[str, int] = {"gpt-4.1": 8_192}
    await model_metadata.fill_missing_contexts(
        "openai", "https://api.openai.com/v1", models, outputs=outputs
    )
    assert models == {
        "gpt-5": 400_000,
        "gpt-4.1": 128_000,
        "unknown-model": None,
    }
    assert outputs == {"gpt-4.1": 8_192, "gpt-5": 16_384}
    assert calls == 1

    # Cached response does not re-download.
    models2: dict[str, int | None] = {"gpt-5": None}
    await model_metadata.fill_missing_contexts(
        "openai", "https://api.openai.com/v1", models2
    )
    assert models2 == {"gpt-5": 400_000}
    assert calls == 1

    # Offline failure preserves last-good catalog and backs off.
    cache._next_refresh = 0.0

    async def fail_download() -> dict[str, dict[str, int]]:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(model_metadata, "_download_catalog", fail_download)
    models3: dict[str, int | None] = {"gpt-5": None}
    await model_metadata.fill_missing_contexts(
        "openai", "https://api.openai.com/v1", models3
    )
    assert models3 == {"gpt-5": 400_000}
