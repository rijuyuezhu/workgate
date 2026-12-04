"""Single-user plugin installation and versioned local package registry."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

_LOCK = asyncio.Lock()
_PACKAGE = re.compile(
    r"(?:@[a-zA-Z0-9._-]+/)?[a-zA-Z0-9._-]+(?:@[a-zA-Z0-9.*^~_+-]+)?"
)
_ID = re.compile(r"[a-f0-9]{32}")
_NODE_SUFFIXES = frozenset({".js", ".mjs", ".cjs"})


def root(state_dir: Path) -> Path:
    return Path(state_dir) / "provider-plugins"


def installed(state_dir: Path) -> dict[str, Any]:
    path = root(state_dir) / "registry.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def entries(state_dir: Path) -> dict[str, Path]:
    return {
        key: Path(item["entry"]) for key, item in installed(state_dir).items()
    }


def _write(state_dir: Path, items: dict[str, Any]) -> None:
    directory = root(state_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = directory / (".registry-" + uuid.uuid4().hex)
    try:
        temporary.write_text(json.dumps(items), encoding="utf-8")
        temporary.replace(directory / "registry.json")
    finally:
        temporary.unlink(missing_ok=True)


def runtime_env():
    return {
        key: os.environ[key]
        for key in (
            "PATH",
            "SystemRoot",
            "WINDIR",
            "TEMP",
            "TMP",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        )
        if key in os.environ
    }


def bun_path(state_dir: Path) -> str | None:
    explicit = os.environ.get("WORKGATE_PROVIDER_PLUGIN_BUN") or os.environ.get(
        "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN"
    )
    if explicit:
        return explicit
    executable = "bun.exe" if os.name == "nt" else "bun"
    candidate = (
        root(state_dir) / "runtime" / "node_modules" / ".bin" / executable
    )
    return shutil.which("bun") or (
        str(candidate) if candidate.is_file() else None
    )


def js_runtime_path(state_dir: Path, entry: Path) -> str | None:
    """Return Bun when available, or Node.js for plain JavaScript plugin modules."""
    found = bun_path(state_dir)
    if found:
        return found
    if entry.suffix.lower() in _NODE_SUFFIXES:
        return shutil.which("node")
    return None


async def _command(*args: str, cwd: Path, timeout: float = 120) -> None:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        env=runtime_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        if await asyncio.wait_for(proc.wait(), timeout):
            raise ValueError("Plugin package installation failed")
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def ensure_bun(state_dir: Path) -> str:
    found = bun_path(state_dir)
    if found:
        return found
    npm = shutil.which("npm")
    if not npm:
        raise ValueError("Bun or npm must be installed on the controller")
    directory = root(state_dir) / "runtime"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Pin the runtime to the same tested version as the image builder.
    await _command(
        npm, "install", "--no-audit", "--no-fund", "bun@1.3.14", cwd=directory
    )
    found = bun_path(state_dir)
    if not found:
        raise ValueError("Bun installation failed")
    return found


def _source(source):
    if not isinstance(source, str) or not source or len(source) > 2048:
        raise ValueError("Invalid plugin source")
    if Path(source).is_absolute():
        path = Path(source).resolve()
        if not path.is_file() or path.suffix not in {
            ".js",
            ".mjs",
            ".ts",
            ".mts",
            ".cjs",
        }:
            raise ValueError("Local plugin must be an existing module file")
        return str(path), True
    if _PACKAGE.fullmatch(source) and not source.startswith(("-", ".")):
        return source, False
    if re.fullmatch(
        r"(?:git\+)?https://[A-Za-z0-9.-]+/[A-Za-z0-9_./-]+(?:#[A-Za-z0-9_./-]+)?",
        source,
    ):
        return source, False
    raise ValueError(
        "Use an npm package, HTTPS Git repository or absolute module path"
    )


def registry(state_dir: Path) -> dict[str, Path]:
    result = entries(state_dir)
    # Retain support for an optional local development manifest.
    location = os.environ.get(
        "WORKGATE_PROVIDER_PLUGIN_MANIFEST"
    ) or os.environ.get("LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST")
    if location:
        raw = json.loads(Path(location).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or len(raw) > 64:
            raise ValueError("Invalid provider plugin manifest")
        for name, entry in raw.items():
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(entry, str)
            ):
                raise ValueError("Invalid provider plugin manifest")
            path = Path(entry)
            if not path.is_absolute() or not path.is_file():
                raise ValueError("Invalid plugin module path")
            result[name] = path.resolve()
    return result


async def remove(state_dir: Path, plugin_id: str) -> None:
    async with _LOCK:
        items = installed(state_dir)
        if plugin_id not in items:
            raise ValueError("Unknown installed plugin")
        items.pop(plugin_id)
        _write(state_dir, items)


def cleanup(state_dir: Path) -> None:
    """Run once at controller startup, before any plugin request."""
    active = {item.get("directory") for item in installed(state_dir).values()}
    try:
        storage_ids = {
            hashlib.sha256(name.encode()).hexdigest()
            for name in registry(state_dir)
        }
    except ValueError, OSError:
        storage_ids = None
    for path in (root(state_dir) / "storage").glob("*"):
        if (
            storage_ids is not None
            and path.is_dir()
            and re.fullmatch(r"[a-f0-9]{64}", path.name)
            and path.name not in storage_ids
        ):
            shutil.rmtree(path, ignore_errors=True)
    for path in root(state_dir).glob("package-*"):
        if path.is_dir() and str(path) not in active:
            shutil.rmtree(path, ignore_errors=True)
