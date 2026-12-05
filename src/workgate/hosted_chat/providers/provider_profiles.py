"""Controller-owned model channels adapted from final v6.0.3 provider_profiles.py.

Storage and validation only. The Control route/transport must authorize access
and enforce the configured network policy before making provider requests.
"""

import json
import re
import sqlite3
import time
from functools import cache
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from ..storage.database import SQLiteDatabase
from ..subagents.virtual_channel_graph import (
    STRATEGIES as _VIRTUAL_STRATEGIES,
)
from ..subagents.virtual_channel_graph import (
    context_windows as _virtual_context_windows,
)
from ..subagents.virtual_channel_graph import (
    physical_members as _virtual_physical_members,
)
from ..web.network import validate_provider_endpoint
from .sampling import validate_sampling

if TYPE_CHECKING:
    from ..storage.credential_cipher import CredentialCipher

_OWNER = "__workgate_controller__"
_PREFIX = "model.provider."
_CHANNEL_PREFIX = "model.channel."
_DEFAULTS = {
    "openai": ("https://api.openai.com/v1", "gpt-4.1-mini"),
    "anthropic": ("https://api.anthropic.com/v1", "claude-sonnet-4-6"),
    "google": (
        "https://generativelanguage.googleapis.com/v1beta",
        "gemini-2.5-flash",
    ),
}
_PROTOCOLS = frozenset(_DEFAULTS) | {"openai-responses"}
# Built-in provider aliases resolve case-insensitively via profile(). Use the
# same aliases when checking references before resetting saved credentials.
_LEGACY_ALIASES = {
    "openai": (
        "openai",
        "openai-compatible",
        "ollama",
        "azureopenai",
        "custom",
    ),
    "anthropic": ("anthropic",),
    "google": ("google", "gemini"),
}
# LibreChat endpointSchema.name must not collide with EModelEndpoint values.
_RESERVED = frozenset(
    {
        "agents",
        "openai",
        "anthropic",
        "google",
        "gemini",
        "custom",
        "azureopenai",
        "assistants",
        "azureassistants",
        "bedrock",
        "gptplugins",
        "chatgptbrowser",
        "ollama",
        "openai-compatible",
    }
)
# Keep channel IDs path-safe while allowing Unicode letters (including CJK).
# The same rule is used for creation, renaming and deletion.
_NAME = re.compile(r"^[^\W\d_][\w .-]{0,63}$")


def canonical_channel(channel: str) -> str:
    """Resolve legacy aliases without rewriting configured channel names."""
    normalized = channel.strip().lower()
    for kind, aliases in _LEGACY_ALIASES.items():
        if normalized in aliases:
            return kind
    return channel


def _valid_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(_NAME.fullmatch(name))
        and name == name.strip()
        and name.lower() not in _RESERVED
        and not name.lower().endswith("assistants")
    )


def validate_connection(body: dict) -> tuple[str, str, str | None]:
    kind = body.get("provider")
    if not isinstance(kind, str) or kind not in _PROTOCOLS:
        raise ValueError("Unsupported model provider")
    base = body.get("base_url")
    if not isinstance(base, str) or not base.strip() or len(base) > 2048:
        raise ValueError("A model provider base URL is required")
    base = base.strip().rstrip("/")
    validate_provider_endpoint(
        base, allow_private_http=body.get("allow_private_http", False)
    )
    key = body.get("api_key")
    if key is not None and (
        not isinstance(key, str)
        or len(key) > 16384
        or any(ord(char) < 32 for char in key)
    ):
        raise ValueError("Invalid model API key")
    return kind, base, (key.strip() or None) if key else None


def _validate_virtual_graph(value: dict, lookup) -> None:
    """Check channel-level cycles, including references to currently missing models."""
    active: set[str] = set()
    visited: set[str] = set()
    name = value["name"]

    def visit(node: dict) -> None:
        channel = node["name"]
        if channel in active:
            raise ValueError("Recursive virtual channel reference: " + channel)
        if channel in visited:
            return
        active.add(channel)
        for members in node["routes"].values():
            for member in members:
                target = member["channel"]
                if target == name:
                    raise ValueError(
                        "Recursive virtual channel reference: " + name
                    )
                try:
                    child = lookup(target)
                except ValueError:
                    continue
                if child["provider"] == "virtual":
                    visit(child)
        active.remove(channel)
        visited.add(channel)

    visit(value)


def _validate_virtual(body: dict, *, lookup) -> dict:
    name = body.get("name")
    if not isinstance(name, str) or not _valid_name(name):
        raise ValueError("Invalid or reserved channel name")
    routes = body.get("routes")
    strategy = body.get("strategy", "priority")
    affinity = body.get("session_affinity", True)
    if (
        strategy not in _VIRTUAL_STRATEGIES
        or type(affinity) is not bool
        or not isinstance(routes, dict)
        or not 1 <= len(routes) <= 128
    ):
        raise ValueError("Invalid virtual channel configuration")
    normalized: dict[str, list[dict]] = {}
    for model, members in routes.items():
        if (
            not isinstance(model, str)
            or not model.strip()
            or model != model.strip()
            or len(model) > 200
            or any(ord(c) < 32 for c in model)
        ):
            raise ValueError("Invalid virtual model identifier")
        if not isinstance(members, list) or not 1 <= len(members) <= 128:
            raise ValueError("Every virtual model requires members")
        seen: set[tuple[str, str]] = set()
        normalized[model] = []
        for member in members:
            if not isinstance(member, dict):
                raise ValueError("Invalid virtual model member")
            channel = member.get("channel")
            target = member.get("model")
            weight = member.get("weight", 1)
            if (
                not isinstance(channel, str)
                or not isinstance(target, str)
                or type(weight) is not int
                or not 1 <= weight <= 10000
            ):
                raise ValueError("Invalid virtual model member")
            if channel == name:
                raise ValueError("Recursive virtual channel reference: " + name)
            stored = lookup(channel)
            if target not in stored["models"]:
                raise ValueError(
                    "Members must reference existing channel models"
                )
            channel = stored.get("name") or stored["provider"]
            if channel == name or (channel, target) in seen:
                raise ValueError("Duplicate or recursive virtual model member")
            seen.add((channel, target))
            normalized[model].append(
                {"channel": channel, "model": target, "weight": weight}
            )
    value = {
        "name": name,
        "provider": "virtual",
        "base_url": "",
        "api_key": None,
        "keyless": False,
        "allow_private_http": False,
        "models": list(normalized),
        "routes": normalized,
        "strategy": strategy,
        "session_affinity": affinity,
        "auto_discover": False,
        "model_contexts": {},
    }
    _validate_virtual_graph(value, lookup)
    sampling = body.get("model_sampling")
    if sampling is not None:
        if (
            not isinstance(sampling, dict)
            or sampling.keys() - normalized.keys()
        ):
            raise ValueError(
                "Sampling defaults must belong to configured models"
            )
        sampling = {
            model: validate_sampling(
                v,
                provider="anthropic"
                if any(
                    stored["provider"] == "anthropic"
                    for _, stored in _virtual_physical_members(
                        value, model, lookup=lookup
                    )
                )
                else None,
            )
            for model, v in sampling.items()
        }
    return {**value, "model_sampling": sampling}


def _validate(body: dict) -> dict:
    kind, base, key = validate_connection(body)
    name = body.get("name")
    if kind == "openai-responses" and name is None:
        raise ValueError("Responses channels require a channel name")
    if name is not None and not _valid_name(name):
        raise ValueError("Invalid or reserved channel name")
    keyless = body.get("keyless", False)
    if type(keyless) is not bool or (
        keyless and (key or kind not in {"openai", "openai-responses"})
    ):
        raise ValueError("Invalid keyless model channel")
    auto_discover = body.get("auto_discover", False)
    if type(auto_discover) is not bool:
        raise ValueError("auto_discover must be a boolean")
    models = body.get("models", [])
    if (
        not isinstance(models, list)
        or (not models and not auto_discover)
        or len(models) > 128
    ):
        raise ValueError("Provide between 1 and 128 model identifiers")
    if any(
        not isinstance(item, str)
        or not item.strip()
        or len(item) > 200
        or any(ord(char) < 32 for char in item)
        for item in models
    ):
        raise ValueError("Invalid model identifier")
    models = list(dict.fromkeys(item.strip() for item in models))
    if kind == "google" and any(
        any(
            char
            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
            for char in item
        )
        for item in models
    ):
        raise ValueError("Unsupported Gemini model identifier")
    model_contexts = body.get("model_contexts", {})
    if not isinstance(model_contexts, dict) or any(
        model not in models
        or type(limit) is not int
        or not 1 <= limit <= 2_000_000
        for model, limit in model_contexts.items()
    ):
        raise ValueError(
            "Model context windows must be integers from 1 to 2000000 for configured models"
        )
    model_sampling = body.get("model_sampling")
    if model_sampling is not None:
        if not isinstance(model_sampling, dict) or model_sampling.keys() - set(
            models
        ):
            raise ValueError(
                "Sampling defaults must belong to configured models"
            )
        model_sampling = {
            model: validate_sampling(value, provider=kind)
            for model, value in model_sampling.items()
        }
    return {
        **({"name": name} if name is not None else {}),
        "provider": kind,
        "base_url": base,
        "models": models,
        "api_key": key,
        "model_contexts": model_contexts,
        "auto_discover": auto_discover,
        "allow_private_http": body.get("allow_private_http", False),
        "keyless": keyless,
        "model_sampling": model_sampling,
    }


def _effective_profile(value: dict, *, lookup=None) -> dict:
    if value.get("provider") == "virtual" and lookup is not None:
        return {
            **value,
            "model_contexts": _virtual_context_windows(value, lookup=lookup),
        }
    return value


def configured(value: dict, *, lookup=None) -> bool:
    if value.get("provider") == "virtual":
        if lookup is None:
            return bool(value.get("models"))
        return any(
            configured(stored, lookup=lookup)
            for model in value.get("models", ())
            for _, stored in _virtual_physical_members(
                value, model, lookup=lookup
            )
        )
    if value.get("oauth_id") and not value.get("provider_plugin"):
        return False
    return bool(
        value["models"]
        and (
            value.get("provider_plugin")
            or value.get("api_key")
            or value.get("api_key_ciphertext")
            or value.get("keyless")
            or (
                value["provider"] in {"openai", "openai-responses"}
                and urlsplit(value["base_url"]).hostname
                in {"127.0.0.1", "localhost", "::1"}
            )
        )
    )


def _redact(value: dict, *, lookup=None) -> dict:
    value = _effective_profile(value, lookup=lookup)
    parsed = urlsplit(value["base_url"])
    return {
        "provider": value["provider"],
        **({"name": value["name"]} if "name" in value else {}),
        "base_url": urlunsplit(
            (
                parsed.scheme,
                parsed.netloc.rsplit("@", 1)[-1],
                parsed.path,
                "",
                "",
            )
        ),
        "allow_private_http": value.get("allow_private_http", False),
        "keyless": value.get("keyless", False),
        "models": value["models"],
        "model_contexts": value.get("model_contexts", {}),
        "model_sampling": value.get("model_sampling") or {},
        "auto_discover": value.get("auto_discover") is True,
        "discovered_model_contexts": value.get("discovered_model_contexts")
        or {},
        "model_context_overrides": value.get("model_context_overrides") or {},
        "model_sync_at": value.get("model_sync_at"),
        "model_sync_error": value.get("model_sync_error"),
        "configured": configured(value, lookup=lookup),
        **(
            {
                k: value[k]
                for k in ("routes", "strategy", "session_affinity")
                if k in value
            }
            if value.get("provider") == "virtual"
            else {}
        ),
        **(
            {"provider_plugin": value["provider_plugin"]["plugin"]}
            if value.get("provider_plugin")
            else {}
        ),
        **(
            {
                "auth_method": value["auth_method"],
                "oauth_error": "Reconnect using a provider plugin",
            }
            if value.get("oauth_id")
            else {}
        ),
    }


def _reference_types(db, name: str, *, legacy: bool = False) -> list[str]:
    # Retain snapshots and chat history; a forced removal must not rewrite the
    # original provider identity to point at unrelated credentials.
    references = (
        ("agents", "json_extract(config,'$.provider')", "Agents"),
        ("runs", "json_extract(state,'$.provider')", "run history"),
        ("conversations", "endpoint", "saved conversations"),
        (
            "agent_versions",
            "json_extract(snapshot,'$.provider')",
            "Agent revisions",
        ),
    )
    aliases = _LEGACY_ALIASES[name] if legacy else ()
    used_by = []
    for table, field, label in references:
        if legacy:
            placeholders = ",".join("?" for _ in aliases)
            query = f"SELECT 1 FROM {table} WHERE LOWER(TRIM({field})) IN ({placeholders}) LIMIT 1"
            params = aliases
        else:
            query = f"SELECT 1 FROM {table} WHERE {field}=? LIMIT 1"
            params = (name,)
        if db.execute(query, params).fetchone():
            used_by.append(label)
    rows = db.execute(
        "SELECT value FROM settings WHERE owner=? AND key LIKE ?",
        (_OWNER, _CHANNEL_PREFIX + "%"),
    ).fetchall()
    for row in rows:
        item = json.loads(row[0])
        if item.get("provider") == "virtual" and any(
            member["channel"] in (aliases if legacy else (name,))
            for members in item.get("routes", {}).values()
            for member in members
        ):
            used_by.append("virtual model channels")
            break
    return used_by


def _is_referenced(db, name: str, *, legacy: bool = False) -> bool:
    return bool(_reference_types(db, name, legacy=legacy))


class ChannelConflict(ValueError):
    def __init__(self, message: str, *, can_force: bool = False) -> None:
        super().__init__(message)
        self.can_force = can_force


_SYNC_ERROR = (
    "Unable to refresh model information. Last successful data is retained."
)


def _apply_catalog(value: dict, catalog: dict, overrides: dict) -> None:
    models = catalog["models"]
    reported = {
        m: n for m, n in catalog["model_contexts"].items() if m in models
    }
    overrides = {m: n for m, n in overrides.items() if m in models}
    value.update(
        models=models,
        discovered_model_contexts=reported,
        model_output_limits={
            m: n
            for m, n in (catalog.get("model_output_limits") or {}).items()
            if m in models
        },
        model_context_overrides=overrides,
        model_contexts={**reported, **overrides},
        model_sync_at=time.time(),
        model_sync_error=None,
    )
    # Only active models need defaults in the editable catalog. Historical
    # conversations and Agent references are not rewritten.
    value["model_sampling"] = {
        m: v
        for m, v in (value.get("model_sampling") or {}).items()
        if m in models
    }


def apply_auto_save(value: dict, previous: dict, catalog: dict | None) -> None:
    overrides = value["model_contexts"]
    if catalog is not None:
        _apply_catalog(value, catalog, overrides)
        return
    if previous.get("auto_discover") is True:
        reported = previous.get("discovered_model_contexts") or {}
    else:
        # An old/manual list is a valid fallback, not discovered metadata.
        reported = {}
        overrides = {**(previous.get("model_contexts") or {}), **overrides}
    _apply_catalog(
        value,
        {
            "models": previous["models"],
            "model_contexts": reported,
            "model_output_limits": previous.get("model_output_limits") or {},
        },
        overrides,
    )
    value["model_sync_at"] = previous.get("model_sync_at")
    value["model_sync_error"] = _SYNC_ERROR


class ProviderRepository:
    def __init__(
        self, database: SQLiteDatabase, cipher: CredentialCipher
    ) -> None:
        self.database = database
        self.cipher = cipher

    @staticmethod
    def _default_profile(provider: str) -> dict:
        base, model = _DEFAULTS[provider]
        return {"provider": provider, "base_url": base, "models": [model]}

    @staticmethod
    def _read(db: sqlite3.Connection, key: str) -> dict | None:
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?", (_OWNER, key)
        ).fetchone()
        return json.loads(row[0]) if row is not None else None

    @staticmethod
    def _stored_channels(db: sqlite3.Connection) -> list[dict]:
        rows = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key LIKE ? ORDER BY key",
            (_OWNER, _CHANNEL_PREFIX + "%"),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    @staticmethod
    def _binding(value: dict) -> str:
        # JSON avoids delimiter ambiguities in channel names and endpoints.
        return json.dumps(
            [
                "model-channel",
                value.get("name", value["provider"]),
                value["provider"],
                value["base_url"],
            ],
            ensure_ascii=False,
        )

    def _secret(self, value: dict) -> str:
        token = value.get("api_key_ciphertext")
        if token is None:
            return ""
        return self.cipher.unseal(token, binding=self._binding(value))[
            "api_key"
        ]

    @classmethod
    def _profile_record(cls, db: sqlite3.Connection, channel: str) -> dict:
        """Resolve the channel in the caller's snapshot without decrypting keys."""
        if not isinstance(channel, str):
            raise ValueError("Invalid model channel")
        normalized = canonical_channel(channel)
        if normalized in _DEFAULTS:
            value = cls._read(db, _PREFIX + normalized) or cls._default_profile(
                normalized
            )
        else:
            value = cls._read(db, _CHANNEL_PREFIX + channel)
            if not value or value.get("name") != channel:
                raise ValueError("Unknown model channel")
        return value

    def profile(self, channel: str, *, effective: bool = True) -> dict:
        """Internal inference profile; never return this object from a public route."""
        with self.database.read_snapshot() as db:
            value = self._profile_record(db, channel)
            if effective and value.get("provider") == "virtual":

                @cache
                def lookup(ch: str) -> dict:
                    return self._profile_record(db, ch)

                value = _effective_profile(value, lookup=lookup)
        return {
            **{k: v for k, v in value.items() if k != "api_key_ciphertext"},
            "api_key": self._secret(value),
        }

    def public_profiles(self) -> dict:
        with self.database.read_snapshot() as db:

            @cache
            def lookup(ch: str) -> dict:
                return self._profile_record(db, ch)

            entries = []
            for kind in _DEFAULTS:
                saved = self._read(db, _PREFIX + kind)
                entries.append(
                    {
                        **_redact(
                            saved or self._default_profile(kind),
                            lookup=lookup,
                        ),
                        "source": "saved" if saved is not None else "default",
                    }
                )
            entries.extend(
                {**_redact(value, lookup=lookup), "source": "named"}
                for value in self._stored_channels(db)
            )
        return {"providers": entries}

    @staticmethod
    def _save_keys(body: dict, value: dict) -> tuple[str | None, str, str]:
        old_name = body.get("previous_name")
        name = value.get("name")
        if old_name is not None and (not _valid_name(old_name) or name is None):
            raise ValueError("Invalid previous channel name")
        assert old_name is None or isinstance(old_name, str)
        renaming = old_name is not None and old_name != name
        key = (
            _CHANNEL_PREFIX + name
            if name is not None
            else _PREFIX + value["provider"]
        )
        previous_key = (
            _CHANNEL_PREFIX + old_name
            if old_name is not None and renaming
            else key
        )
        return old_name, key, previous_key

    def save(self, body: dict) -> dict:
        if body.get("provider") == "virtual":
            with self.database.read_snapshot() as db:

                @cache
                def lookup(ch: str) -> dict:
                    return self._profile_record(db, ch)

                value = _validate_virtual(body, lookup=lookup)
            return self._save_validated(body, value)
        value = _validate(body)
        if value["auto_discover"]:
            raise ValueError(
                "Automatic discovery requires the model discovery service"
            )
        return self._save_validated(body, value)

    def _save_validated(
        self,
        body: dict,
        value: dict,
        *,
        prepared: tuple[str | None, dict | None] | None = None,
    ) -> dict:
        old_name, key, previous_key = self._save_keys(body, value)
        name = value.get("name")
        renaming = old_name is not None and old_name != name
        supplied = value.pop("api_key")
        if supplied:
            # Initialize outside the profile transaction: the key identity
            # itself is committed before any encrypted record can be saved.
            self.cipher.initialize()
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT value FROM settings WHERE owner=? AND key=?",
                (_OWNER, previous_key),
            ).fetchone()
            raw = row[0] if row is not None else None
            if prepared is not None and raw != prepared[0]:
                raise ChannelConflict(
                    "Channel changed during discovery; retry saving"
                )
            previous = json.loads(raw) if raw is not None else None
            if name is not None:
                existing = self._stored_channels(db)
                if any(
                    ch["name"].lower() == name.lower()
                    and ch["name"] not in {name, old_name}
                    for ch in existing
                ):
                    raise ChannelConflict("Channel name already exists")
                if len(existing) >= 64 and not (
                    renaming or previous is not None
                ):
                    raise ValueError("At most 64 named channels are supported")
                if (renaming or previous is None) and _is_referenced(db, name):
                    raise ChannelConflict(
                        "Channel name is retained by saved history; select another name"
                    )
            if old_name is not None and renaming:
                if previous is None:
                    raise KeyError("Original channel no longer exists")
                if self._read(db, key) is not None:
                    raise ChannelConflict("Channel name already exists")
                if _is_referenced(db, old_name):
                    raise ChannelConflict(
                        "Channel is referenced by saved conversations or Agents"
                    )
            previous = previous or {}
            if previous and previous.get("provider") != value["provider"]:
                raise ChannelConflict(
                    "Existing channel provider type cannot be changed"
                )
            if previous.get("oauth_id"):
                raise ChannelConflict(
                    "Reconnect the legacy channel using a provider plugin"
                )
            if previous.get("provider_plugin"):
                if (
                    supplied is not None
                    or value["base_url"] != previous["base_url"]
                    or value["provider"] != previous["provider"]
                    or value["auto_discover"]
                    or set(value["models"])
                    - set(previous["provider_plugin"]["models"])
                ):
                    raise ValueError(
                        "Plugin channel authentication, endpoint and model source cannot be changed"
                    )
                value["provider_plugin"] = previous["provider_plugin"]
                value["model_output_limits"] = previous.get(
                    "model_output_limits", {}
                )
            if "keyless" not in body and supplied is None:
                value["keyless"] = previous.get("keyless", False)
            if value["keyless"]:
                secret = ""
            elif supplied is not None:
                secret = supplied
            elif previous.get("api_key_ciphertext"):
                if previous["base_url"] != value["base_url"]:
                    raise ValueError(
                        "Enter an API key or explicitly choose keyless at a changed endpoint"
                    )
                secret = self._secret(previous)
            else:
                secret = ""
            if secret:
                if supplied is None and not renaming:
                    value["api_key_ciphertext"] = previous["api_key_ciphertext"]
                else:
                    value["api_key_ciphertext"] = self.cipher.seal(
                        {"api_key": secret}, binding=self._binding(value)
                    )
            if value["model_sampling"] is None:
                value["model_sampling"] = {
                    model: sampling
                    for model, sampling in (
                        previous.get("model_sampling") or {}
                    ).items()
                    if value["auto_discover"] or model in value["models"]
                }
            if prepared is not None:
                apply_auto_save(value, previous, prepared[1])
            db.execute(
                "INSERT INTO settings(owner,key,value) VALUES(?,?,?) ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                (_OWNER, key, json.dumps(value)),
            )
            if renaming:
                db.execute(
                    "DELETE FROM settings WHERE owner=? AND key=?",
                    (_OWNER, previous_key),
                )
        return self.public_profiles()

    def delete(
        self,
        *,
        name: str | None = None,
        legacy_provider: str | None = None,
        force: bool = False,
    ) -> dict:
        if (name is None) == (legacy_provider is None) or type(
            force
        ) is not bool:
            raise ValueError("Specify a named or saved legacy channel")
        if legacy_provider is not None:
            if legacy_provider not in _DEFAULTS:
                raise ValueError("Invalid legacy channel")
            key = _PREFIX + legacy_provider
            target = legacy_provider
        else:
            if not isinstance(name, str) or not _valid_name(name):
                raise ValueError("Invalid named channel")
            key = _CHANNEL_PREFIX + name
            target = name
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            references = _reference_types(
                db, target, legacy=legacy_provider is not None
            )
            if references and (not force or legacy_provider is not None):
                raise ChannelConflict(
                    "Channel is referenced by " + ", ".join(references),
                    can_force=legacy_provider is None,
                )
            current = self._read(db, key)
            if current and current.get("oauth_id"):
                db.execute(
                    "DELETE FROM settings WHERE owner=? AND key=?",
                    (_OWNER, "model.oauth.refresh." + current["oauth_id"]),
                )
            db.execute(
                "DELETE FROM settings WHERE owner=? AND key=?", (_OWNER, key)
            )
        return self.public_profiles()
