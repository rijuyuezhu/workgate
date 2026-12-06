"""Shared stateless validation and response helpers for WebUI adapters."""

from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from starlette.responses import JSONResponse

from workgate_control.oauth.core.context import (
    MissingOAuthScopeError,
    require_oauth_scopes,
)


def require_scopes(*required: str) -> None:
    """Map a missing WebUI OAuth scope to the same HTTP 403 response."""
    try:
        require_oauth_scopes(tuple(dict.fromkeys(required)))
    except MissingOAuthScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def json_ok(data: Any = None, message: str = "") -> JSONResponse:
    """Return the standard WebUI success envelope."""
    return JSONResponse({"ok": True, "message": message, "data": data})


def json_error(exc: Exception, status_code: int = 400) -> JSONResponse:
    """Return the common WebUI exception envelope."""
    return JSONResponse(
        {
            "ok": False,
            "error": type(exc).__name__,
            "message": str(exc),
        },
        status_code=status_code,
    )


def bounded_text(
    value: Any,
    *,
    field: str,
    max_bytes: int,
    default: str = "",
    allow_empty: bool = True,
) -> str:
    """Normalize stripped text and enforce its encoded byte limit."""
    normalized = str(value if value is not None else default).strip()
    if not normalized and not allow_empty:
        raise ValueError(f"{field} is required")
    if len(normalized.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field} exceeds {max_bytes} encoded bytes")
    return normalized


def bounded_int(
    value: Any,
    *,
    field: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """Normalize an integer and enforce an inclusive range."""
    if value in {None, ""}:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if not minimum <= normalized <= maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return normalized


def sorted_entry_payloads(
    entries: list[Any],
    payload_factory: Callable[[Any], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert file entries to UI payloads and sort directories first."""
    rows = [payload_factory(entry) for entry in entries]
    rows.sort(
        key=lambda item: (
            0 if item["type"] == "dir" else 1,
            str(item["name"]).casefold(),
            str(item["name"]),
        )
    )
    return rows
