"""Prepared, isolated Hosted Chat SPA routes; not mounted until acceptance."""

import base64
import hashlib
import html
import importlib.util
import re
from pathlib import Path, PurePosixPath

from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

_ENTRY = '<base href="/" />'
_INLINE_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL)
_PAGES = (
    "",
    "login",
    "control",
    "control/{section}",
    "c",
    "c/{conversation_id}",
    "search",
    "projects",
    "projects/{project_id}",
    "skills",
    "skills/{skill_id}",
    "skills/{skill_id}/edit",
    "agents",
    "agents/{category}",
    "oauth/success",
    "oauth/error",
)
_ROOT_ASSETS = {
    "manifest.webmanifest",
    "registerSW.js",
    "sw.js",
    "sw-heal.js",
    "robots.txt",
}


def _packaged_assets() -> Path:
    spec = importlib.util.find_spec("workgate_chat.hosted_chat")
    locations = list(spec.submodule_search_locations or ()) if spec else []
    for location in locations:
        packaged = Path(location) / "workspace_assets"
        if (packaged / "index.html").is_file():
            return packaged
    packaged = (
        Path(locations[0]) / "workspace_assets"
        if locations
        else Path(__file__).resolve().parents[2]
        / "hosted_chat"
        / "workspace_assets"
    )
    if (packaged / "index.html").is_file():
        return packaged
    resolved = Path(__file__).resolve()
    for parent_index in (6, 4):
        if len(resolved.parents) <= parent_index:
            continue
        source_dist = (
            resolved.parents[parent_index]
            / "ui"
            / "workspace"
            / "client"
            / "dist"
        )
        if (source_dist / "index.html").is_file():
            return source_dist
    return packaged


def _script_hashes(index: str) -> str:
    return " ".join(
        "'sha256-"
        + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        + "'"
        for attrs, body in _INLINE_SCRIPT.findall(index)
        if not re.search(r"\bsrc\s*=", attrs)
    )


def workspace_asset_routes(
    ui_path: str, *, asset_dir: Path | None = None
) -> list[Route]:
    """Build the shell beneath the normalized native UI path.

    Assets are public static bytes only. The API keeps its independent auth
    boundary. This factory deliberately has no application registration yet.
    """
    prefix = ui_path + "/chat"
    root = (asset_dir or _packaged_assets()).resolve()

    async def index(_request: Request) -> Response:
        try:
            source = (root / "index.html").read_text(encoding="utf-8")
        except OSError, UnicodeError:
            return Response("Hosted Chat assets unavailable", status_code=503)
        if source.count(_ENTRY) != 1:
            return Response("Invalid Hosted Chat entry point", status_code=503)
        rendered = source.replace(
            _ENTRY, f'<base href="{html.escape(prefix + "/", quote=True)}" />'
        )
        hashes = _script_hashes(rendered)
        return HTMLResponse(
            rendered,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    f"default-src 'self'; script-src 'self' 'wasm-unsafe-eval' {hashes}; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                    "font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; "
                    "base-uri 'self'; frame-ancestors 'none'; form-action 'self'; object-src 'none'"
                ),
            },
        )

    async def redirect(_request: Request) -> Response:
        return RedirectResponse(prefix + "/", status_code=307)

    async def asset(request: Request) -> Response:
        relative = request.path_params["path"]
        path = PurePosixPath(relative)
        if (
            not path.parts
            or path.is_absolute()
            or "\\" in relative
            or ".." in path.parts
            or not (
                path.parts[0] in {"assets", "monaco"}
                or (
                    len(path.parts) == 1
                    and (
                        relative in _ROOT_ASSETS
                        or re.fullmatch(r"workbox-[a-zA-Z0-9_-]+\.js", relative)
                    )
                )
            )
        ):
            return Response(status_code=404)
        try:
            file = (root / path).resolve()
            if not file.is_relative_to(root) or not file.is_file():
                return Response(status_code=404)
        except OSError, ValueError:
            return Response(status_code=404)
        media_type = (
            "application/javascript"
            if file.suffix == ".js"
            else "application/manifest+json"
            if file.suffix == ".webmanifest"
            else None
        )
        return FileResponse(
            file,
            media_type=media_type,
            headers={
                "Cache-Control": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return [
        Route(prefix, redirect),
        *(Route(prefix + "/" + page, index) for page in _PAGES),
        Route(prefix + "/{path:path}", asset),
    ]
