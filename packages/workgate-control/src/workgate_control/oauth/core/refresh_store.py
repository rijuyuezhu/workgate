"""Persistent storage and rotation for OAuth connector refresh grants."""

import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

from authlib.oauth2.rfc6749.errors import (
    InvalidGrantError,
    InvalidScopeError,
    OAuth2Error,
)

from workgate_core.persistence import StateStore

from .security import oauth_signing_secret
from .urls import canonical_resource, issuer_url

REFRESH_STORE_VERSION = 1
MAX_REFRESH_GRANTS = 4_096
REFRESH_IDLE_TTL_S = 90 * 24 * 60 * 60
DEFAULT_CONNECTOR_ACCESS_TTL_S = 3_600

_REFRESH_FAMILY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{24}$")
_REFRESH_SECRET_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
_REFRESH_SIG_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class InvalidTargetError(OAuth2Error):
    """RFC 8707 invalid_target error for resource indicator mismatches."""

    error = "invalid_target"
    """OAuth error code returned for invalid or mismatched resource targets."""

    status_code = 400
    """HTTP status code used for invalid_target responses."""


def _refresh_signature(value: str) -> str:
    """Compute the HMAC-SHA256 signature for a refresh token payload."""
    return hmac.new(
        oauth_signing_secret().encode(),
        f"wg-refresh-v1:{value}".encode(),
        hashlib.sha256,
    ).hexdigest()


def parse_refresh_family(token: str) -> str | None:
    """Validate refresh token structure and HMAC, returning its family id."""
    if not token or len(token) > 256:
        return None
    parts = token.split(".")
    if (
        len(parts) != 3
        or not _REFRESH_FAMILY_PATTERN.fullmatch(parts[0])
        or not _REFRESH_SECRET_PATTERN.fullmatch(parts[1])
        or not _REFRESH_SIG_PATTERN.fullmatch(parts[2])
    ):
        return None
    expected = _refresh_signature(f"{parts[0]}.{parts[1]}")
    if not hmac.compare_digest(expected, parts[2]):
        return None
    return parts[0]


def _token_digest(token: str) -> str:
    """Hash one refresh token for storage and replay detection."""
    return hashlib.sha256(token.encode()).hexdigest()


def _mint_family_token(family: str, row: dict[str, Any], *, now: int) -> str:
    """Rotate one refresh grant row in place and return the new bearer token."""
    value = f"{family}.{secrets.token_urlsafe(32)}"
    token = f"{value}.{_refresh_signature(value)}"
    row["digest"] = _token_digest(token)
    row["expires_at"] = now + REFRESH_IDLE_TTL_S
    return token


def _read_grants(store: StateStore, *, now: int) -> dict[str, dict[str, Any]]:
    """Read live non-expired refresh grants inside an active store transaction."""
    path = store.layout.oauth_refresh_grants_path
    try:
        payload = store.read_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Unable to read OAuth refresh store: {path}"
        ) from exc
    if payload is None:
        return {}
    if (
        not isinstance(payload, dict)
        or payload.get("version") != REFRESH_STORE_VERSION
    ):
        raise RuntimeError(f"Unsupported OAuth refresh store format: {path}")
    raw_grants = payload.get("grants")
    if not isinstance(raw_grants, dict):
        raise RuntimeError(f"Invalid OAuth refresh store contents: {path}")
    live: dict[str, dict[str, Any]] = {}
    for family, row in raw_grants.items():
        if not isinstance(family, str) or not isinstance(row, dict):
            continue
        expires_at = row.get("expires_at")
        if isinstance(expires_at, int) and expires_at > now:
            live[family] = dict(row)
    return live


def _write_grants(store: StateStore, grants: dict[str, dict[str, Any]]) -> None:
    """Persist live refresh grants atomically inside an active store transaction."""
    path = store.layout.oauth_refresh_grants_path
    store.write_json(
        path,
        {
            "version": REFRESH_STORE_VERSION,
            "grants": grants,
        },
    )


def issue_refresh_grant(
    store: StateStore,
    *,
    client_id: str,
    scope: str,
    resource: str,
    issuer: str | None = None,
    now: int | None = None,
) -> str | None:
    """Persist a new refresh grant family, returning None if capacity is full."""
    current_time = int(time.time()) if now is None else now
    bound_issuer = issuer_url() if issuer is None else issuer
    path = store.layout.oauth_refresh_grants_path
    with store.transaction(path):
        grants = _read_grants(store, now=current_time)
        if len(grants) >= MAX_REFRESH_GRANTS:
            return None
        family = secrets.token_urlsafe(18)
        while family in grants:
            family = secrets.token_urlsafe(18)
        row: dict[str, Any] = {
            "client_id": client_id,
            "scope": scope,
            "resource": resource,
            "issuer": bound_issuer,
        }
        token = _mint_family_token(family, row, now=current_time)
        grants[family] = row
        _write_grants(store, grants)
    return token


def rotate_refresh_grant(
    store: StateStore,
    *,
    token: str,
    client_id: str,
    requested_resource: str | None = None,
    requested_scope: str | None = None,
    now: int | None = None,
) -> tuple[str, str, str]:
    """Validate and rotate one refresh grant, returning (token, scope, resource)."""
    family = parse_refresh_family(token)
    if family is None or not client_id:
        raise InvalidGrantError(description="Invalid refresh token")

    current_time = int(time.time()) if now is None else now
    current_issuer = issuer_url()
    path = store.layout.oauth_refresh_grants_path
    with store.transaction(path):
        grants = _read_grants(store, now=current_time)
        row = grants.get(family)
        if (
            not row
            or row.get("client_id") != client_id
            or row.get("issuer") != current_issuer
        ):
            raise InvalidGrantError(description="Invalid refresh token")

        expected_digest = row.get("digest")
        if not isinstance(expected_digest, str) or not hmac.compare_digest(
            expected_digest, _token_digest(token)
        ):
            # A correctly signed but superseded token indicates replay; revoke family.
            grants.pop(family, None)
            _write_grants(store, grants)
            raise InvalidGrantError(description="Replayed refresh token")

        stored_resource = str(row.get("resource") or "")
        resource = canonical_resource(stored_resource)
        if resource is None or (
            requested_resource
            and canonical_resource(requested_resource) != resource
        ):
            raise InvalidTargetError(description="Resource mismatch")

        granted_scope = str(row.get("scope") or "")
        scope = granted_scope
        if requested_scope is not None:
            requested_items = set(requested_scope.split())
            granted_items = granted_scope.split()
            if not requested_items or not requested_items.issubset(
                granted_items
            ):
                raise InvalidScopeError(
                    description="Requested scope exceeds granted scope"
                )
            scope = " ".join(
                item for item in granted_items if item in requested_items
            )

        row["scope"] = scope
        row["resource"] = resource
        replacement = _mint_family_token(family, row, now=current_time)
        _write_grants(store, grants)
    return replacement, scope, resource


def revoke_refresh_grant(
    store: StateStore,
    *,
    token: str,
    client_id: str,
    now: int | None = None,
) -> bool:
    """Revoke one refresh grant family when token, client, and issuer match."""
    family = parse_refresh_family(token)
    if family is None or not client_id:
        return False

    current_time = int(time.time()) if now is None else now
    current_issuer = issuer_url()
    path = store.layout.oauth_refresh_grants_path
    with store.transaction(path):
        grants = _read_grants(store, now=current_time)
        row = grants.get(family)
        if (
            row
            and row.get("client_id") == client_id
            and row.get("issuer") == current_issuer
        ):
            grants.pop(family, None)
            _write_grants(store, grants)
            return True
    return False
