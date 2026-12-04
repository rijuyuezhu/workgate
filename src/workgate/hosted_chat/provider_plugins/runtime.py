"""Optional provider runtime and HTTPX streaming adapter."""

import asyncio
import hashlib
import json
import shutil
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from .packages import registry

HOST = Path(__file__).with_name("host.mjs")
MAX_FRAME = 2 * 1024 * 1024


class PluginError(ValueError):
    """Sanitized runtime error, never include plugin output or credentials."""


class Process:
    def __init__(self, process, timeout):
        self.process = process
        self.timeout = timeout
        self.id = 0
        self.busy = False
        self.on_auth: Callable[[Any], None] | None = None
        self.release_account_lock = lambda: None

    async def send(self, method, params):
        self.id += 1
        self.busy = True
        wire = (
            json.dumps(
                {"id": self.id, "method": method, "params": params}
            ).encode()
            + b"\n"
        )
        try:
            self.process.stdin.write(wire)
            await asyncio.wait_for(self.process.stdin.drain(), self.timeout)
        except (TimeoutError, OSError) as exc:
            raise PluginError("Provider plugin request failed") from exc

    async def receive(self):
        try:
            while True:
                data = await asyncio.wait_for(
                    self.process.stdout.readline(), self.timeout
                )
                if not data:
                    raise PluginError("Provider plugin stopped")
                frame = json.loads(data)
                if (
                    not isinstance(frame, dict)
                    or frame.get("id") != self.id
                    or "error" in frame
                ):
                    raise PluginError("Provider plugin operation failed")
                if frame.get("event") == "auth":
                    if self.on_auth is None:
                        raise PluginError(
                            "Unexpected provider plugin credential update"
                        )
                    self.on_auth(frame["auth"])
                    continue
                if "event" not in frame:
                    self.busy = False
                return frame
        except (TimeoutError, OSError, ValueError, KeyError) as exc:
            raise PluginError("Provider plugin operation failed") from exc

    async def call(self, method, params):
        await self.send(method, params)
        result = await self.receive()
        if "result" not in result or "event" in result:
            raise PluginError("Invalid provider plugin response")
        return result["result"]

    async def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        if self.process.returncode is None and not self.busy:
            # Give V2's setup cleanup a chance on a normal unload, without
            # letting a plugin hold the controller open during cancellation.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), 0.5)
        if self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.kill()
        await self.process.wait()


# Cap concurrent subprocesses across model and configuration calls.
_slots = asyncio.Semaphore(16)


@asynccontextmanager
async def open_plugin(state_dir: Path, name: str, timeout: float = 30):
    entry = registry(state_dir).get(name)
    if entry is None:
        raise PluginError("Provider plugin is not installed")
    async with open_entry(state_dir, entry, timeout, plugin_id=name) as value:
        yield value


@asynccontextmanager
async def open_entry(
    state_dir: Path,
    entry: Path,
    timeout: float = 30,
    *,
    plugin_id: str | None = None,
):
    from .packages import js_runtime_path, root, runtime_env

    runtime_bin = js_runtime_path(state_dir, entry)
    if not runtime_bin:
        raise PluginError("Provider plugins require Bun")
    env = runtime_env()
    async with _slots:
        try:
            proc = await asyncio.create_subprocess_exec(
                runtime_bin,
                str(HOST),
                cwd=str(entry.parent),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=MAX_FRAME,
            )
        except OSError as exc:
            raise PluginError(
                "Could not start provider plugin runtime"
            ) from exc
        host = Process(proc, timeout)
        try:
            storage = (
                root(state_dir)
                / "storage"
                / hashlib.sha256((plugin_id or str(entry)).encode()).hexdigest()
            )
            catalog = await host.call(
                "init", {"entry": str(entry), "storage": str(storage)}
            )
            yield host, catalog
        finally:
            await host.close()


async def install(
    state_dir: Path, source: Any, *, plugin_id: str | None = None
) -> str:
    from . import packages

    source, local = packages._source(source)
    async with packages._LOCK:
        items = packages.installed(state_dir)
        if plugin_id is not None and (
            not packages._ID.fullmatch(plugin_id) or plugin_id not in items
        ):
            raise ValueError("Unknown installed plugin")
        if plugin_id is None and any(
            item["source"] == source for item in items.values()
        ):
            raise ValueError("Plugin source is already installed")
        if len(items) >= 64 and plugin_id is None:
            raise ValueError("Too many installed plugins")
        if (
            not local
            or packages.js_runtime_path(state_dir, Path(source)) is None
        ):
            await packages.ensure_bun(state_dir)
        directory = packages.root(state_dir) / ("package-" + uuid.uuid4().hex)
        try:
            if local:
                entry = Path(source)
            else:
                bun = await packages.ensure_bun(state_dir)
                directory.mkdir(mode=0o700, parents=True)
                (directory / "package.json").write_text(
                    '{"private":true}', encoding="utf-8"
                )
                await packages._command(
                    bun,
                    "add",
                    "--exact",
                    "--ignore-scripts",
                    source,
                    cwd=directory,
                )
                dependencies = json.loads(
                    (directory / "package.json").read_text(encoding="utf-8")
                ).get("dependencies", {})
                if len(dependencies) != 1:
                    raise ValueError("Could not identify installed package")
                package = next(iter(dependencies))
                entry = directory / "entry.mjs"
                specifier = json.dumps(package)
                entry.write_text(
                    f"import * as plugin from {specifier};\nexport * from {specifier};\nexport default plugin.default;\n",
                    encoding="utf-8",
                )
            # Validate before publishing the entry to existing channels.
            identity = plugin_id or uuid.uuid4().hex
            async with open_entry(state_dir, entry, 30, plugin_id=identity) as (
                _,
                catalog,
            ):
                if not catalog:
                    raise ValueError("Plugin declares no compatible providers")
            items[identity] = {
                "source": source,
                "entry": str(entry),
                "directory": str(directory) if not local else None,
            }
            packages._write(state_dir, items)
            return identity
        except BaseException:
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
            raise
