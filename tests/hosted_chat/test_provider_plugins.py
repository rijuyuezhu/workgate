"""Tests for hosted chat provider plugins, lifecycle, V2 host, and routes (#546)."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest
from starlette.exceptions import HTTPException

from workgate_chat.hosted_chat.provider_plugins import (
    accounts,
    flows,
    model_channel_metadata,
    packages,
    routes,
    runtime,
)
from workgate_chat.hosted_chat.providers.provider_profiles import (
    _CHANNEL_PREFIX,
    _OWNER,
    ChannelConflict,
    ProviderRepository,
)
from workgate_chat.hosted_chat.providers.providers import (
    provider_config,
    stream_model,
)
from workgate_chat.hosted_chat.storage.credential_cipher import CredentialCipher
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "provider_plugins"
ACME = FIXTURES / "acme.mjs"
V2 = FIXTURES / "v2.mjs"


def _parse_body(raw: bytes | memoryview) -> dict:
    return json.loads(bytes(raw))


def _repo(tmp_path: Path) -> ProviderRepository:
    db = SQLiteDatabase(tmp_path)
    return ProviderRepository(db, CredentialCipher(db))


@pytest.mark.parametrize(
    "source",
    [
        None,
        "",
        "-package",
        "./missing.mjs",
        "x" * 2049,
        "http://example.org/plugin",
        "/missing.mjs",
    ],
)
def test_invalid_install_sources(source: object) -> None:
    with pytest.raises(ValueError):
        packages._source(source)


def test_metadata_and_source_validation(tmp_path: Path) -> None:
    local = tmp_path / "plugin.mjs"
    local.touch()
    assert packages._source(str(local)) == (str(local.resolve()), True)
    assert packages._source("@scope/plugin@1.2.3") == (
        "@scope/plugin@1.2.3",
        False,
    )
    assert (
        packages._source("git+https://example.org/org/plugin.git#main")[1]
        is False
    )

    base = {
        "id": "cat-model",
        "apiId": "wire-model",
        "npm": "@ai-sdk/openai-compatible",
        "api": "http://localhost:8000/v1/",
        "context": 64000,
        "output": 4096,
    }
    meta = model_channel_metadata(base)
    assert meta == {
        "provider": "openai",
        "base_url": "http://localhost:8000/v1",
        "model": "cat-model",
        "wire_model": "wire-model",
        "context_window": 64000,
        "max_output_tokens": 4096,
    }
    for bad in (
        {"npm": "@ai-sdk/unknown"},
        {"api": None},
        {"api": "http://example.com/v1"},
        {"api": "https://user:pass@example.com/v1"},
        {"api": "https://example.com/bad path"},
        {"id": ""},
        {"apiId": 42},
    ):
        with pytest.raises(ValueError):
            model_channel_metadata({**base, **bad})


@pytest.mark.asyncio
async def test_packages_command_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", raising=False)
    monkeypatch.delenv(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST", raising=False
    )
    await packages._command(sys.executable, "-c", "pass", cwd=tmp_path)
    with pytest.raises(ValueError, match="installation failed"):
        await packages._command(
            sys.executable, "-c", "raise SystemExit(1)", cwd=tmp_path
        )
    with pytest.raises(TimeoutError):
        await packages._command(
            sys.executable,
            "-c",
            "import time; time.sleep(10)",
            cwd=tmp_path,
            timeout=0.1,
        )

    plugin_id = await runtime.install(tmp_path, str(ACME))
    assert plugin_id in packages.installed(tmp_path)
    with pytest.raises(ValueError, match="already installed"):
        await runtime.install(tmp_path, str(ACME))

    stale_pkg = packages.root(tmp_path) / "package-orphan"
    stale_pkg.mkdir(parents=True)
    stale_storage = packages.root(tmp_path) / "storage" / ("0" * 64)
    stale_storage.mkdir(parents=True)
    active_storage = (
        packages.root(tmp_path)
        / "storage"
        / hashlib.sha256(plugin_id.encode()).hexdigest()
    )
    active_storage.mkdir(parents=True, exist_ok=True)
    packages.cleanup(tmp_path)
    assert not stale_pkg.exists()
    assert not stale_storage.exists()
    assert active_storage.exists()

    await packages.remove(tmp_path, plugin_id)
    assert plugin_id not in packages.installed(tmp_path)
    with pytest.raises(ValueError, match="Unknown installed plugin"):
        await packages.remove(tmp_path, plugin_id)


@pytest.mark.asyncio
async def test_acme_plugin_routes_connect_refresh_stream_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", raising=False)
    monkeypatch.delenv(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST", raising=False
    )
    repo = _repo(tmp_path)

    listed = _parse_body(
        (await routes.handle_plugin_request(repo, tmp_path, method="GET")).body
    )
    assert listed == {"plugins": [], "installed": {}}

    installed = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "install", "source": str(ACME)},
            )
        ).body
    )
    plugin_id = installed["plugin"]
    assert plugin_id in installed["plugins"]

    inspected = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "inspect", "plugin": plugin_id},
            )
        ).body
    )
    assert inspected["providers"][0]["id"] == "acme"

    connected = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={
                    "action": "connect",
                    "plugin": plugin_id,
                    "provider": "acme",
                    "method": 0,
                    "name": "Acme",
                    "answers": {"region": "local"},
                    "api_key": "acme-secret-key",
                },
            )
        ).body
    )
    assert connected == {"name": "Acme"}

    # Cannot remove plugin while channel references it.
    with pytest.raises(HTTPException) as exc_info:
        await routes.handle_plugin_request(
            repo,
            tmp_path,
            method="POST",
            body={"action": "remove", "plugin": plugin_id},
        )
    assert exc_info.value.status_code == 409

    # Channel is configured and streams through PluginTransport.
    public = repo.public_profiles()
    acme_pub = next(p for p in public["providers"] if p.get("name") == "Acme")
    assert acme_pub["configured"] is True
    assert acme_pub["provider_plugin"] == plugin_id

    cfg = provider_config(repo, "Acme")
    assert cfg.plugin is not None
    chunks: list[str] = []
    async for event in stream_model(cfg, [{"role": "user", "content": "hi"}]):
        if isinstance(event, str):
            chunks.append(event)
    assert "".join(chunks)

    # Refresh succeeds and preserves identity.
    refreshed = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "refresh", "name": "Acme"},
            )
        ).body
    )
    assert refreshed == {"name": "Acme"}

    # Deleting channel unlocks plugin removal.
    repo.delete(name="Acme")
    removed = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "remove", "plugin": plugin_id},
            )
        ).body
    )
    assert removed["plugins"] == []


@pytest.mark.asyncio
async def test_v2_plugin_oauth_flow_usage_and_legacy_channel_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", raising=False)
    monkeypatch.delenv(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST", raising=False
    )
    repo = _repo(tmp_path)

    # Seed a legacy oauth_id channel to verify rejection & reconnect via replace=True.
    legacy = {
        "provider": "openai-responses",
        "name": "LegacyChat",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-5"],
        "auto_discover": False,
        "oauth_id": "legacy-oauth-1",
        "auth_method": "chatgpt",
    }
    with repo.database.connect() as db:
        db.execute(
            "INSERT INTO settings(owner,key,value) VALUES(?,?,?)",
            (_OWNER, _CHANNEL_PREFIX + "LegacyChat", json.dumps(legacy)),
        )
    pub = next(
        p
        for p in repo.public_profiles()["providers"]
        if p.get("name") == "LegacyChat"
    )
    assert pub["configured"] is False
    assert pub["oauth_error"] == "Reconnect using a provider plugin"
    with pytest.raises(ValueError, match="Legacy account channel"):
        provider_config(repo, "LegacyChat")
    with pytest.raises(ChannelConflict, match="provider plugin"):
        repo.save(
            {
                "name": "LegacyChat",
                "provider": "openai-responses",
                "base_url": "https://api.openai.com/v1",
                "models": ["gpt-5"],
            }
        )

    plugin_id = await runtime.install(tmp_path, str(V2))
    inspected = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "inspect", "plugin": plugin_id},
            )
        ).body
    )
    provider_id = inspected["providers"][0]["id"]
    oauth_method = next(
        m["index"]
        for m in inspected["providers"][0]["methods"]
        if m["type"] == "oauth"
    )

    started = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={
                    "action": "authorize",
                    "plugin": plugin_id,
                    "provider": provider_id,
                    "method": oauth_method,
                    "name": "LegacyChat",
                    "replace": True,
                    "answers": {
                        "region": "global",
                        "count": "3",
                        "features": ["a", "b"],
                        "enabled": "true",
                    },
                },
            )
        ).body
    )
    flow_id = started["flow"]
    if started.get("method") == "code":
        await routes.handle_plugin_request(
            repo,
            tmp_path,
            method="POST",
            body={"action": "code", "flow": flow_id, "code": "fixture-v2"},
        )
    final_status = None
    for _ in range(50):
        st = _parse_body(
            (
                await routes.handle_plugin_request(
                    repo,
                    tmp_path,
                    method="POST",
                    body={"action": "status", "flow": flow_id},
                )
            ).body
        )
        if st["state"] != "pending":
            final_status = st
            break
        await asyncio.sleep(0.05)
    assert final_status == {"state": "connected", "name": "LegacyChat"}

    usage = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "usage", "name": "LegacyChat"},
            )
        ).body
    )
    assert "usage" in usage

    # Accounts optimistic concurrency rejects stale expected credentials.
    loaded = accounts.load(repo, "LegacyChat")
    binding = dict(loaded["provider_plugin"])
    accounts.save_auth(
        repo, "LegacyChat", binding, {"type": "api", "key": "k2"}
    )
    with pytest.raises(ValueError, match="changed"):
        accounts.save_auth(
            repo,
            "LegacyChat",
            {**binding, "credentials": "stale"},
            {"type": "api", "key": "k3"},
        )

    await flows.shutdown()


@pytest.mark.asyncio
async def test_provider_plugin_error_paths_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. accounts validation & error paths
    for bad in (
        None,
        {},
        {"type": "unknown"},
        {"type": "api", "key": ""},
        {"type": "oauth", "access": ""},
    ):
        with pytest.raises(ValueError, match="Invalid plugin credentials"):
            accounts.validate_auth(bad)
    repo = _repo(tmp_path)
    assert accounts.unseal(repo, {"auth": {"type": "api", "key": "k"}}) == {
        "type": "api",
        "key": "k",
    }
    with pytest.raises(ValueError, match="unavailable"):
        accounts.unseal(repo, {"credentials": "corrupt"})
    with pytest.raises(ValueError, match="no longer exists"):
        accounts.load(repo, "Missing")
    with pytest.raises(ValueError, match="no longer exists"):
        accounts.save_auth(repo, "Missing", {}, {"type": "api", "key": "k"})

    # 2. runtime manifest loading & error paths
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"local-acme": str(ACME)}), encoding="utf-8")
    monkeypatch.setenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", str(manifest))
    reg = runtime.registry(tmp_path)
    assert reg["local-acme"] == ACME.resolve()
    manifest.write_text(json.dumps(["bad"]), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid provider plugin manifest"):
        runtime.registry(tmp_path)
    manifest.write_text(
        json.dumps({"x": "relative/path.mjs"}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Invalid plugin module path"):
        runtime.registry(tmp_path)
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST")

    # 3. packages ensure_bun error when neither bun nor npm exists
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_BUN", raising=False)
    monkeypatch.delenv("LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN", raising=False)
    monkeypatch.setattr(packages.shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="Bun or npm"):
        await packages.ensure_bun(tmp_path)
    assert packages.js_runtime_path(tmp_path, Path("x.ts")) is None
    monkeypatch.undo()

    # 4. flows cancel, submit errors, unknown flow, prompt & update routes
    plugin_id = await runtime.install(tmp_path, str(ACME))
    prompt_res = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={
                    "action": "prompt",
                    "plugin": plugin_id,
                    "provider": "acme",
                    "method": 0,
                    "answers": {},
                },
            )
        ).body
    )
    assert "question" in prompt_res

    updated = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "update", "plugin": plugin_id},
            )
        ).body
    )
    assert plugin_id in updated["installed"]

    started = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={
                    "action": "authorize",
                    "plugin": plugin_id,
                    "provider": "acme",
                    "method": 1,
                    "name": "AcmeOAuth",
                },
            )
        ).body
    )
    flow_id = started["flow"]
    with pytest.raises(HTTPException):
        await routes.handle_plugin_request(
            repo,
            tmp_path,
            method="POST",
            body={"action": "code", "flow": flow_id, "code": "   "},
        )
    cancelled = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={"action": "cancel", "flow": flow_id},
            )
        ).body
    )
    assert cancelled == {"ok": True}
    with pytest.raises(HTTPException):
        await routes.handle_plugin_request(
            repo,
            tmp_path,
            method="POST",
            body={"action": "status", "flow": "missing"},
        )
    with pytest.raises(HTTPException):
        await routes.handle_plugin_request(
            repo,
            tmp_path,
            method="POST",
            body={"action": "bogus"},
        )


@pytest.mark.asyncio
async def test_packages_bun_install_and_npm_entry_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKGATE_PROVIDER_PLUGIN_BUN", "/custom/bun")
    assert packages.bun_path(tmp_path) == "/custom/bun"
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_BUN")

    # Mock npm installing bun into root(tmp_path)/runtime/node_modules/.bin/bun
    monkeypatch.setattr(
        packages.shutil,
        "which",
        lambda name: "/usr/bin/npm" if name == "npm" else None,
    )

    async def _fake_npm(*_args: str, cwd: Path, timeout: float = 120) -> None:
        bin_dir = cwd / "node_modules" / ".bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (
            bin_dir / ("bun.exe" if sys.platform == "win32" else "bun")
        ).write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(packages, "_command", _fake_npm)
    installed_bun = await packages.ensure_bun(tmp_path)
    assert installed_bun.endswith(("bun", "bun.exe"))

    # Unknown plugin_id on update raises ValueError
    with pytest.raises(ValueError, match="Unknown installed plugin"):
        await runtime.install(tmp_path, str(ACME), plugin_id="0" * 32)


@pytest.mark.asyncio
async def test_flows_edge_cases_prune_limits_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    monkeypatch.setattr(flows, "_flows", {})
    loop = asyncio.get_running_loop()

    # Expired flow with running task gets cancelled and pruned.
    expired_task = asyncio.create_task(asyncio.sleep(60))
    flows._flows["expired"] = flows.Flow(
        expires=0.0,
        ready=loop.create_future(),
        code=loop.create_future(),
        task=expired_task,
    )
    flows._prune()
    assert "expired" not in flows._flows
    await asyncio.gather(expired_task, return_exceptions=True)
    assert expired_task.cancelled()

    # start() failure when plugin is not installed sets failed state and cleans up.
    with pytest.raises(ValueError, match="Provider sign-in could not start"):
        await flows.start(tmp_path, "nonexistent-plugin", {}, lambda c, a: "x")
    assert flows._flows == {}

    # submit() on non-code flow raises ValueError.
    non_code_flow = flows.Flow(
        expires=float("inf"),
        ready=loop.create_future(),
        code=loop.create_future(),
        descriptor={"method": "auto"},
    )
    flows._flows["auto-1"] = non_code_flow
    with pytest.raises(ValueError, match="not waiting for a code"):
        flows.submit("auto-1", "123")

    # shutdown() cancels and clears active flows.
    active_task = asyncio.create_task(asyncio.sleep(60))
    non_code_flow.task = active_task
    await flows.shutdown()
    assert flows._flows == {}
    assert active_task.cancelled()

    # _MAX_FLOWS limit raises ValueError.
    for idx in range(flows._MAX_FLOWS):
        flows._flows[f"f-{idx}"] = flows.Flow(
            expires=float("inf"),
            ready=loop.create_future(),
            code=loop.create_future(),
        )
    with pytest.raises(ValueError, match="Too many pending plugin sign-ins"):
        await flows.start(tmp_path, "any", {}, lambda c, a: "x")

    # Ensure open_plugin exception inside start() works cleanly too.
    flows._flows.clear()

    @asynccontextmanager
    async def _boom(*_args, **_kwargs):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr(flows, "open_plugin", _boom)
    with pytest.raises(ValueError, match="Provider sign-in could not start"):
        await flows.start(tmp_path, "any", {}, lambda c, a: "x")


@pytest.mark.asyncio
async def test_runtime_error_paths_and_npm_install_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    class _FakeStdin:
        def __init__(self, *, fail_drain: bool = False) -> None:
            self.fail_drain = fail_drain
            self.closed = False

        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            if self.fail_drain:
                raise OSError("broken pipe")

        def close(self) -> None:
            self.closed = True

    class _FakeStdout:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = list(lines)

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

    class _FakeProc:
        def __init__(
            self, lines: list[bytes], *, fail_drain: bool = False
        ) -> None:
            self.stdin = _FakeStdin(fail_drain=fail_drain)
            self.stdout = _FakeStdout(lines)
            self.returncode: int | None = 0

        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            pass

    # send() OSError -> PluginError
    proc_send_err = runtime.Process(_FakeProc([], fail_drain=True), 5)
    with pytest.raises(runtime.PluginError, match="request failed"):
        await proc_send_err.send("ping", {})

    # receive() EOF -> PluginError
    proc_eof = runtime.Process(_FakeProc([]), 5)
    proc_eof.id = 1
    with pytest.raises(runtime.PluginError, match="stopped|operation failed"):
        await proc_eof.receive()

    # receive() error frame -> PluginError
    proc_err = runtime.Process(_FakeProc([b'{"id": 1, "error": "bad"}\n']), 5)
    proc_err.id = 1
    with pytest.raises(runtime.PluginError, match="operation failed"):
        await proc_err.receive()

    # receive() unexpected auth event when on_auth is None -> PluginError
    proc_auth = runtime.Process(
        _FakeProc([b'{"id": 1, "event": "auth", "auth": {}}\n']), 5
    )
    proc_auth.id = 1
    with pytest.raises(runtime.PluginError, match="operation failed"):
        await proc_auth.receive()

    # call() frame without result -> PluginError
    proc_bad_call = runtime.Process(
        _FakeProc([b'{"id": 1, "event": "chunk", "data": ""}\n']), 5
    )
    with pytest.raises(runtime.PluginError, match="Invalid provider plugin"):
        await proc_bad_call.call("ping", {})

    # open_plugin missing plugin -> PluginError
    with pytest.raises(runtime.PluginError, match="not installed"):
        async with runtime.open_plugin(tmp_path, "missing-id"):
            pass  # pragma: no cover

    # open_entry with no JS runtime -> PluginError
    monkeypatch.setattr(packages, "js_runtime_path", lambda *a, **kw: None)
    with pytest.raises(runtime.PluginError, match="require Bun"):
        async with runtime.open_entry(tmp_path, ACME):
            pass  # pragma: no cover

    # open_entry create_subprocess_exec OSError -> PluginError
    monkeypatch.setattr(
        packages, "js_runtime_path", lambda *a, **kw: "/bin/no-such-bin"
    )

    async def _fail_spawn(*_a, **_kw):
        raise OSError("no exec")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_spawn)
    with pytest.raises(runtime.PluginError, match="Could not start"):
        async with runtime.open_entry(tmp_path, ACME):
            pass  # pragma: no cover

    # Non-local npm install happy path + empty catalog cleanup + 64-plugin cap
    async def _fake_bun(_state_dir: Path) -> str:
        return "/fake/bun"

    async def _fake_bun_add(*args, cwd: Path | None = None, **_kw) -> None:
        assert cwd is not None
        if any("multi-dep" in str(a) for a in args):
            (cwd / "package.json").write_text(
                json.dumps({"dependencies": {"a": "1", "b": "2"}}),
                encoding="utf-8",
            )
        else:
            (cwd / "package.json").write_text(
                json.dumps({"dependencies": {"demo-pkg": "1.0.0"}}),
                encoding="utf-8",
            )

    catalog_to_return: list[dict[str, object]] = [{"id": "demo", "methods": []}]

    @asynccontextmanager
    async def _fake_open_entry(
        _state_dir: Path, _entry: Path, _timeout: float, **_kw
    ):
        yield object(), catalog_to_return

    monkeypatch.setattr(packages, "ensure_bun", _fake_bun)
    monkeypatch.setattr(packages, "_command", _fake_bun_add)
    monkeypatch.setattr(runtime, "open_entry", _fake_open_entry)

    installed_id = await runtime.install(tmp_path, "demo-pkg@1.0.0")
    assert installed_id in packages.installed(tmp_path)

    # Ambiguous dependencies -> ValueError and package directory cleaned up
    with pytest.raises(
        ValueError, match="Could not identify installed package"
    ):
        await runtime.install(tmp_path, "multi-dep@1.0.0")

    # Empty catalog -> ValueError and package directory cleaned up
    catalog_to_return = []
    with pytest.raises(ValueError, match="declares no compatible providers"):
        await runtime.install(tmp_path, "empty-pkg@1.0.0")

    # 64-plugin cap -> ValueError
    monkeypatch.setattr(
        packages,
        "installed",
        lambda _sd: {
            f"{i:032x}": {"source": f"pkg-{i}", "entry": "/x"}
            for i in range(64)
        },
    )
    with pytest.raises(ValueError, match="Too many installed plugins"):
        await runtime.install(tmp_path, "pkg-65@1.0.0")


@pytest.mark.asyncio
async def test_open_account_serializes_concurrent_refresh_and_rejects_stale_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKGATE_PROVIDER_PLUGIN_MANIFEST", raising=False)
    monkeypatch.delenv(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST", raising=False
    )
    repo = _repo(tmp_path)
    plugin_id = await runtime.install(tmp_path, str(ACME))
    connected = _parse_body(
        (
            await routes.handle_plugin_request(
                repo,
                tmp_path,
                method="POST",
                body={
                    "action": "connect",
                    "plugin": plugin_id,
                    "provider": "acme",
                    "method": 0,
                    "name": "ConcurrentAcme",
                    "answers": {"region": "local"},
                    "api_key": "initial-key",
                },
            )
        ).body
    )
    assert connected == {"name": "ConcurrentAcme"}

    entered_first = asyncio.Event()
    order: list[str] = []
    second_seen_auth: dict[str, object] = {}

    async def _first() -> None:
        async with accounts.open_account(repo, "ConcurrentAcme") as (
            host,
            _catalog,
            _value,
            auth,
        ):
            assert auth["key"] == "initial-key"
            order.append("first-enter")
            entered_first.set()
            await asyncio.sleep(0.05)
            assert host.on_auth is not None
            host.on_auth({"type": "api", "key": "rotated-key"})
            order.append("first-exit")

    async def _second() -> None:
        await entered_first.wait()
        async with accounts.open_account(repo, "ConcurrentAcme") as (
            _host,
            _catalog,
            _value,
            auth,
        ):
            order.append("second-enter")
            second_seen_auth.update(auth)

    await asyncio.gather(_first(), _second())
    assert order == ["first-enter", "first-exit", "second-enter"]
    assert second_seen_auth["key"] == "rotated-key"

    # Rejects stale expected snapshot when channel identity/plugin/provider mismatches.
    with pytest.raises(ValueError, match="Plugin channel changed"):
        async with accounts.open_account(
            repo,
            "ConcurrentAcme",
            expected={
                "identity": "stale-identity",
                "plugin": plugin_id,
                "provider": "acme",
            },
        ):
            pass  # pragma: no cover
