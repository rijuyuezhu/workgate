"""Provider plugin configuration within the existing single-user settings."""

import json
import uuid
from pathlib import Path
from typing import Any

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from ..providers.provider_profiles import (
    _CHANNEL_PREFIX,
    _OWNER,
    ProviderRepository,
    _validate,
)
from . import flows, model_channel_metadata, packages, runtime
from .accounts import load, open_account, seal, unseal
from .runtime import open_plugin, registry


def result(
    value: dict[str, Any], *, headers: dict[str, str] | None = None
) -> JSONResponse:
    merged = {"Cache-Control": "no-store", **(headers or {})}
    return JSONResponse(value, headers=merged)


def _channel(repo: ProviderRepository, catalog, name, plugin, auth):
    models = [model_channel_metadata(model) for model in catalog["models"]]
    if not models:
        raise ValueError("Provider plugin has no available models")
    kind, base = models[0]["provider"], models[0]["base_url"]
    if any(m["provider"] != kind or m["base_url"] != base for m in models):
        raise ValueError(
            "A plugin channel must use a single API protocol and base URL"
        )
    by_id = {m["model"]: m for m in models}
    value = _validate(
        {
            "provider": kind,
            "name": name,
            "base_url": base,
            "models": list(by_id),
            "auto_discover": False,
            "model_contexts": {
                key: m["context_window"]
                for key, m in by_id.items()
                if 1 <= m.get("context_window", 0) <= 2_000_000
            },
        }
    )
    if not value.get("name"):
        raise ValueError("A plugin channel requires a name")
    value["api_key"] = ""
    value["model_output_limits"] = {
        key: m["max_output_tokens"]
        for key, m in by_id.items()
        if m.get("max_output_tokens")
    }
    value["provider_plugin"] = {
        "plugin": plugin,
        "provider": catalog["id"],
        "credentials": seal(repo, auth),
        "identity": uuid.uuid4().hex,
        "models": {key: m["wire_model"] for key, m in by_id.items()},
    }
    return value


def _preserve_options(updated, previous):
    updated["model_sampling"] = {
        m: v
        for m, v in (previous.get("model_sampling") or {}).items()
        if m in updated["models"]
    }
    updated["model_contexts"].update(
        {
            m: v
            for m, v in previous.get("model_contexts", {}).items()
            if m in updated["models"]
        }
    )


def _save(repo: ProviderRepository, value, *, replace=False, expected=None):
    name = value["name"]
    with repo.database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key LIKE ?",
            (_OWNER, _CHANNEL_PREFIX + "%"),
        ).fetchall()
        existing = [json.loads(row[0]) for row in rows]
        match = next(
            (ch for ch in existing if ch["name"].lower() == name.lower()), None
        )
        if replace:
            if (
                not match
                or match["name"] != name
                or match != expected
                or not (match.get("provider_plugin") or match.get("oauth_id"))
            ):
                raise HTTPException(
                    409, detail="Channel changed; reconnect again"
                )
            _preserve_options(value, match)
            db.execute(
                "UPDATE settings SET value=? WHERE owner=? AND key=?",
                (json.dumps(value), _OWNER, _CHANNEL_PREFIX + name),
            )
        else:
            if match:
                raise HTTPException(409, detail="Channel name already exists")
            if len(existing) >= 64:
                raise HTTPException(
                    400, detail="At most 64 named channels are supported"
                )
            db.execute(
                "INSERT INTO settings(owner,key,value) VALUES(?,?,?)",
                (_OWNER, _CHANNEL_PREFIX + name, json.dumps(value)),
            )


def _listed(state_dir: Path):
    installed = packages.installed(state_dir)
    return {
        "plugins": sorted(registry(state_dir)),
        "installed": {key: value["source"] for key, value in installed.items()},
    }


async def _remove(repo: ProviderRepository, state_dir: Path, plugin: str):
    with repo.database.connect() as db:
        rows = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key LIKE ?",
            (_OWNER, _CHANNEL_PREFIX + "%"),
        ).fetchall()
    if any(
        (json.loads(row[0]).get("provider_plugin") or {}).get("plugin")
        == plugin
        for row in rows
    ):
        raise HTTPException(
            409, detail="Delete or reconnect channels using this plugin first"
        )
    await packages.remove(state_dir, plugin)


async def _refresh(
    repo: ProviderRepository,
    name: str,
    *,
    usage: bool = False,
    headers: dict[str, str] | None = None,
):
    async with open_account(repo, name) as (host, _, snapshot, auth):
        binding = snapshot["provider_plugin"]
        params = {"provider": binding["provider"], "auth": auth}
        if usage:
            return result(
                {"usage": await host.call("usage", params)}, headers=headers
            )
        discovered = await host.call("discover", params)
        # open_account may have persisted a refreshed credential.
        current = load(repo, name)
        if current["provider_plugin"].get("identity") != binding.get(
            "identity"
        ):
            raise ValueError("Plugin channel changed")
        updated = _channel(
            repo,
            discovered,
            name,
            binding["plugin"],
            unseal(repo, current["provider_plugin"]),
        )
        if (updated["provider"], updated["base_url"]) != (
            snapshot["provider"],
            snapshot["base_url"],
        ):
            raise ValueError(
                "Provider plugin endpoint changed; reconnect explicitly"
            )
        updated["provider_plugin"]["identity"] = binding.get("identity")
        _preserve_options(updated, current)
        with repo.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM settings WHERE owner=? AND key=?",
                (_OWNER, _CHANNEL_PREFIX + name),
            ).fetchone()
            if not row or json.loads(row[0]) != current:
                raise HTTPException(
                    409, detail="Channel changed; retry refreshing"
                )
            db.execute(
                "UPDATE settings SET value=? WHERE owner=? AND key=?",
                (json.dumps(updated), _OWNER, _CHANNEL_PREFIX + name),
            )
        return result({"name": name}, headers=headers)


def _setting(repo: ProviderRepository, key: str) -> Any:
    with repo.database.read_snapshot() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?",
            (_OWNER, key),
        ).fetchone()
    return json.loads(row[0]) if row else None


async def handle_plugin_request(
    repo: ProviderRepository,
    state_dir: Path,
    *,
    method: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    try:
        if method == "GET":
            return result(_listed(state_dir), headers=headers)
        if not isinstance(body, dict):
            raise ValueError("Invalid provider plugin operation")
        action = body.get("action")
        if action in {"status", "code", "cancel"}:
            flow = body.get("flow")
            if not isinstance(flow, str):
                raise ValueError("Sign-in flow required")
            if action == "status":
                return result(flows.status(flow), headers=headers)
            if action == "code":
                flows.submit(flow, body.get("code"))
            else:
                await flows.cancel(flow)
            return result({"ok": True}, headers=headers)
        plugin = body.get("plugin")
        if action == "install":
            identity = await runtime.install(state_dir, body.get("source"))
            return result(
                {"plugin": identity, **_listed(state_dir)}, headers=headers
            )
        if action in {"update", "remove"}:
            installed_map = packages.installed(state_dir)
            if not isinstance(plugin, str) or plugin not in installed_map:
                raise ValueError("Unknown installed plugin")
            if action == "update":
                await runtime.install(
                    state_dir,
                    body.get("source") or installed_map[plugin]["source"],
                    plugin_id=plugin,
                )
            else:
                await _remove(repo, state_dir, plugin)
            return result(_listed(state_dir), headers=headers)
        if action in {"usage", "refresh"}:
            name = body.get("name")
            if not isinstance(name, str):
                raise ValueError("Channel name required")
            return await _refresh(
                repo, name, usage=action == "usage", headers=headers
            )
        if not isinstance(plugin, str) or action not in {
            "inspect",
            "prompt",
            "connect",
            "authorize",
        }:
            raise ValueError("Invalid provider plugin operation")
        async with open_plugin(state_dir, plugin) as (host, catalog):
            if action == "inspect":
                return result({"providers": catalog}, headers=headers)
            provider = body.get("provider")
            method_idx = body.get("method")
            if not isinstance(provider, str) or type(method_idx) is not int:
                raise ValueError(
                    "Invalid provider plugin authentication method"
                )
            selected = next((p for p in catalog if p["id"] == provider), None)
            chosen = (
                next(
                    (
                        m
                        for m in selected["methods"]
                        if m["index"] == method_idx
                    ),
                    None,
                )
                if selected
                else None
            )
            if not chosen:
                raise ValueError(
                    "Unknown provider plugin authentication method"
                )
            params = {
                "provider": provider,
                "method": method_idx,
                "answers": body.get("answers", {}),
            }
            if action == "prompt":
                return result(
                    await host.call("prompt", params), headers=headers
                )
            name = body.get("name")
            if not isinstance(name, str):
                raise ValueError("Channel name required")
            replace = body.get("replace") is True
            expected = (
                _setting(repo, _CHANNEL_PREFIX + name) if replace else None
            )

            def save(discovered, auth):
                value = _channel(repo, discovered, name, plugin, auth)
                _save(repo, value, replace=replace, expected=expected)
                return value["name"]

            if action == "connect" and chosen["type"] == "api":
                auth = await host.call(
                    "apiKey", {**params, "key": body.get("api_key")}
                )
                latest = auth

                def update(value):
                    nonlocal latest
                    latest = value

                host.on_auth = update
                discovered = await host.call(
                    "discover", {"provider": provider, "auth": auth}
                )
                return result(
                    {"name": save(discovered, latest)}, headers=headers
                )
            if action != "authorize" or chosen["type"] != "oauth":
                raise ValueError("Invalid plugin sign-in method")
        return result(
            await flows.start(state_dir, plugin, params, save), headers=headers
        )
    except HTTPException:
        raise
    except (ValueError, OSError, KeyError, TypeError, TimeoutError) as exc:
        raise HTTPException(
            400,
            detail="Provider plugin operation failed; check configuration and credentials",
        ) from exc
