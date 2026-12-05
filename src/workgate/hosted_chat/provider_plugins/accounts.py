"""Per-channel credential snapshots and serialized plugin authentication."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx

from ..providers.provider_profiles import (
    _CHANNEL_PREFIX,
    _OWNER,
    ProviderRepository,
)
from .runtime import PluginError, open_plugin

_CREDENTIAL_BINDING = "provider-plugin"

_locks = WeakValueDictionary()


def channel_lock(name):
    lock = _locks.get(name)
    if lock is None:
        lock = asyncio.Lock()
        _locks[name] = lock
    return lock


def validate_auth(auth):
    if not isinstance(auth, dict) or len(json.dumps(auth)) > 65536:
        raise ValueError("Invalid plugin credentials")
    if auth.get("type") == "api":
        if not isinstance(auth.get("key"), str) or not auth["key"]:
            raise ValueError("Invalid plugin credentials")
    elif auth.get("type") == "oauth":
        if (
            not isinstance(auth.get("access"), str)
            or not auth["access"]
            or not isinstance(auth.get("refresh"), str)
            or type(auth.get("expires")) not in {float, int}
        ):
            raise ValueError("Invalid plugin credentials")
    else:
        raise ValueError("Invalid plugin credentials")
    return auth


def seal(repo: ProviderRepository, auth: dict[str, Any]) -> str:
    if repo.cipher is None:
        raise ValueError("Plugin credential cipher is unavailable")
    repo.cipher.initialize()
    return repo.cipher.seal(validate_auth(auth), binding=_CREDENTIAL_BINDING)


def unseal(repo: ProviderRepository, binding: dict[str, Any]) -> dict[str, Any]:
    if "auth" in binding:
        # Support the first development implementation; next write seals it.
        return validate_auth(binding["auth"])
    try:
        if repo.cipher is None:
            raise ValueError("Plugin credential cipher is unavailable")
        raw = repo.cipher.unseal(
            binding["credentials"], binding=_CREDENTIAL_BINDING
        )
        return validate_auth(raw)
    except Exception as exc:
        raise ValueError(
            "Plugin credentials are unavailable; reconnect the channel"
        ) from exc


def load(repo: ProviderRepository, name: str) -> dict[str, Any]:
    with repo.database.read_snapshot() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?",
            (_OWNER, _CHANNEL_PREFIX + name),
        ).fetchone()
    value = json.loads(row[0]) if row else None
    if not isinstance(value, dict) or not value.get("provider_plugin"):
        raise ValueError("Plugin channel no longer exists")
    return value


def save_auth(
    repo: ProviderRepository,
    name: str,
    expected: dict[str, Any],
    auth: dict[str, Any],
) -> None:
    """A stale stream cannot overwrite a newer sign-in or resurrect a deletion."""
    credentials = seal(repo, auth)
    database = repo.database
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?",
            (_OWNER, _CHANNEL_PREFIX + name),
        ).fetchone()
        if not row:
            raise ValueError("Plugin channel no longer exists")
        value = json.loads(row[0])
        binding = value.get("provider_plugin") or {}
        if binding.get("identity") != expected.get("identity") or (
            binding.get("plugin"),
            binding.get("provider"),
        ) != (expected.get("plugin"), expected.get("provider")):
            raise ValueError("Plugin channel changed; retry")
        if binding.get("credentials") != expected.get(
            "credentials"
        ) or binding.get("auth") != expected.get("auth"):
            raise ValueError("Plugin credentials changed; retry")
        binding.pop("auth", None)
        binding["credentials"] = credentials
        db.execute(
            "UPDATE settings SET value=? WHERE owner=? AND key=?",
            (json.dumps(value), _OWNER, _CHANNEL_PREFIX + name),
        )
    expected.clear()
    expected.update(binding)


@asynccontextmanager
async def open_account(
    repo: ProviderRepository,
    name: str,
    *,
    timeout: float = 30,
    expected: dict[str, Any] | None = None,
):
    """Serialize operations that may rotate a refresh token for this channel."""
    lock = channel_lock(name)
    await lock.acquire()
    held = True

    def release():
        nonlocal held
        if held:
            held = False
            lock.release()

    try:
        value = load(repo, name)
        binding = value["provider_plugin"]
        if expected and (
            binding.get("identity"),
            binding["plugin"],
            binding["provider"],
        ) != (
            expected.get("identity"),
            expected["plugin"],
            expected["provider"],
        ):
            raise ValueError("Plugin channel changed; retry")
        auth = unseal(repo, binding)
        state_dir = Path(repo.database.root).parent
        async with open_plugin(state_dir, binding["plugin"], timeout) as (
            host,
            catalog,
        ):

            def persist(updated):
                save_auth(repo, name, binding, updated)

            host.on_auth = persist
            host.release_account_lock = release
            yield host, catalog, value, auth
    finally:
        release()


class PluginStream(httpx.AsyncByteStream):
    def __init__(self, host, context):
        self.host = host
        self.context = context
        self.closed = False

    async def __aiter__(self):
        try:
            while True:
                frame = await self.host.receive()
                if "result" in frame and "event" not in frame:
                    return
                if frame.get("event") != "chunk":
                    raise PluginError("Invalid provider plugin stream")
                yield base64.b64decode(frame["data"], validate=True)
        except (ValueError, KeyError) as exc:
            raise httpx.ReadError("Provider plugin stream failed") from exc
        finally:
            await self.aclose()

    async def aclose(self):
        if not self.closed:
            self.closed = True
            await self.context.__aexit__(None, None, None)


class PluginTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        binding,
        protocol,
        timeout,
        *,
        repo=None,
        state_dir: Path | None = None,
    ):
        self.binding = binding
        self.protocol = protocol
        self.timeout = timeout
        self.repo = repo
        self.state_dir = state_dir or (
            Path(repo.database.root).parent if repo is not None else None
        )

    async def handle_async_request(self, request):
        if self.binding.get("channel"):
            if self.repo is None:
                raise PluginError("Plugin repository is unavailable")
            context = open_account(
                self.repo,
                self.binding["channel"],
                timeout=self.timeout,
                expected=self.binding,
            )
            host, _, value, auth = await context.__aenter__()
            if (
                value["provider_plugin"]["models"].get(self.binding["model"])
                != self.binding["wire_model"]
            ):
                await context.__aexit__(None, None, None)
                raise PluginError("Plugin model changed; retry")
        else:
            if self.state_dir is None:
                raise PluginError("Plugin state directory is unavailable")
            context = open_plugin(
                self.state_dir, self.binding["plugin"], self.timeout
            )
            host, _ = await context.__aenter__()
            auth = self.binding["auth"]
        try:
            await host.send(
                "fetch",
                {
                    "provider": self.binding["provider"],
                    "auth": auth,
                    "protocol": self.protocol,
                    "wireModel": self.binding["wire_model"],
                    "model": self.binding.get("model"),
                    "sessionID": self.binding.get("session_id"),
                    "url": str(request.url),
                    "httpMethod": request.method,
                    "headers": dict(request.headers),
                    "body": (await request.aread()).decode("utf-8"),
                },
            )
            head = await host.receive()
            host.release_account_lock()
            if head.get("event") != "head" or not isinstance(
                head.get("status"), int
            ):
                raise PluginError("Invalid provider plugin response head")
            # Fetch already decoded content-encoding; HTTPX must not decode it twice.
            headers = [
                (key, val)
                for key, val in head["headers"]
                if key.lower()
                not in {
                    "content-encoding",
                    "content-length",
                    "transfer-encoding",
                }
            ]
            return httpx.Response(
                head["status"],
                headers=headers,
                stream=PluginStream(host, context),
            )
        except BaseException:
            await context.__aexit__(None, None, None)
            raise


def client_options(config: Any) -> dict[str, Any]:
    if config.plugin:
        return {
            "transport": PluginTransport(
                {**config.plugin, "session_id": config.session_id},
                config.provider,
                config.timeout_s,
                repo=getattr(config, "plugin_repository", None),
                state_dir=getattr(config, "plugin_state_dir", None),
            )
        }
    return {}
