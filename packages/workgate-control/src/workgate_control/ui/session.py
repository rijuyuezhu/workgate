"""Persistent, purpose-isolated WebUI browser sessions."""

import hashlib
import hmac
import ipaddress
import secrets
import time
from typing import Any
from urllib.parse import urlparse

import idna
import jwt

from workgate_control.oauth.core.security import oauth_signing_secret
from workgate_control.oauth.core.state import oauth_state
from workgate_control.oauth.core.urls import base_url, issuer_url
from workgate_core.config.control import get_control_config

from .session_registry import SESSION_TTL, WebAuthStore

UI_SESSION_COOKIE_PREFIX = "workgate-ui-session"
UI_CSRF_COOKIE_PREFIX = "workgate-ui-csrf"
UI_CSRF_HEADER = "x-workgate-ui-csrf"
UI_SESSION_BINDING_HEADER = "x-workgate-ui-binding"
UI_SESSION_BINDING_PROTOCOL_PREFIX = "workgate-ui-binding."
UI_SESSION_BINDING_STORAGE_KEY = "workgate-ui-session-binding"
UI_SESSION_ESTABLISHED_STORAGE_KEY = "workgate-ui-session-established"
UI_SESSION_UNBOUNDED_SOURCE_TTL_S = SESSION_TTL
UI_SESSION_TOKEN_USE = "human-ui-session"
_UI_SESSION_BINDING_MIN_LENGTH = 43
_UI_SESSION_BINDING_MAX_LENGTH = 128


def _session_signing_key() -> bytes:
    """Derive a signing key that cannot mint or validate OAuth bearer tokens."""
    return hmac.digest(
        oauth_signing_secret().encode("utf-8"),
        b"workgate-human-ui-session-v1",
        "sha256",
    )


def ui_session_audience(origin: str | None = None) -> str:
    """Return the origin-bound audience used by WebUI session tokens."""
    settings = get_control_config()
    resolved_origin = (
        ui_origin() if origin is None else canonical_ui_origin(origin)
    )
    return f"{resolved_origin}{settings.ui_path}"


def _parse_browser_ipv4_number(part: str) -> int:
    """Parse one WHATWG IPv4 number component."""
    radix = 10
    digits = part
    if digits[:2].lower() == "0x":
        radix = 16
        digits = digits[2:]
    elif len(digits) >= 2 and digits.startswith("0"):
        radix = 8
        digits = digits[1:]
    if not digits:
        return 0
    valid_digits = {
        8: "01234567",
        10: "0123456789",
        16: "0123456789abcdefABCDEF",
    }[radix]
    if any(character not in valid_digits for character in digits):
        raise ValueError("Invalid browser IPv4 number")
    return int(digits, radix)


def _canonical_browser_ipv4(hostname: str) -> str | None:
    """Return WHATWG-style IPv4 text, or None for a non-numeric hostname."""
    normalized = hostname.removesuffix(".")
    parts = normalized.split(".")
    last_part = parts[-1]
    try:
        _parse_browser_ipv4_number(last_part)
    except ValueError:
        if not last_part.isascii() or not last_part.isdigit():
            return None

    if not 1 <= len(parts) <= 4:
        raise ValueError("WebUI origin IPv4 hostname is invalid")
    try:
        numbers = [_parse_browser_ipv4_number(part) for part in parts]
    except ValueError as exc:
        raise ValueError("WebUI origin IPv4 hostname is invalid") from exc
    if any(number > 255 for number in numbers[:-1]):
        raise ValueError("WebUI origin IPv4 hostname is invalid")
    last_limit = 256 ** (5 - len(numbers))
    if numbers[-1] >= last_limit:
        raise ValueError("WebUI origin IPv4 hostname is invalid")

    ipv4_value = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        ipv4_value += number * 256 ** (3 - index)
    return str(ipaddress.IPv4Address(ipv4_value))


def canonical_ui_origin(url: str) -> str:
    """Return an origin serialized with browser-compatible URL semantics."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname
    if not scheme or hostname is None:
        raise ValueError("WebUI origin must include a scheme and hostname")

    browser_ipv4 = _canonical_browser_ipv4(hostname)
    if browser_ipv4 is not None:
        host = browser_ipv4
    else:
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            try:
                host = idna.encode(
                    hostname,
                    uts46=True,
                    transitional=False,
                ).decode("ascii")
            except idna.IDNAError as exc:
                raise ValueError("WebUI origin hostname is invalid") from exc
        else:
            host = address.compressed.lower()
            if address.version == 6:
                host = f"[{host}]"

    port = parsed.port
    default_port = {"http": 80, "https": 443}.get(scheme)
    if port is not None and port != default_port:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def ui_origin() -> str:
    """Return the canonical browser origin configured for the service."""
    return canonical_ui_origin(base_url())


def _ui_cookie_namespace(origin: str) -> str:
    """Return a stable namespace so same-host service ports cannot collide."""
    return hashlib.sha256(origin.encode("utf-8")).hexdigest()[:12]


def ui_session_cookie_name(origin: str | None = None) -> str:
    """Return the origin-scoped WebUI session cookie name."""
    resolved_origin = (
        ui_origin() if origin is None else canonical_ui_origin(origin)
    )
    return f"{UI_SESSION_COOKIE_PREFIX}-{_ui_cookie_namespace(resolved_origin)}"


def ui_csrf_cookie_name(origin: str | None = None) -> str:
    """Return the origin-scoped WebUI CSRF cookie name."""
    resolved_origin = (
        ui_origin() if origin is None else canonical_ui_origin(origin)
    )
    return f"{UI_CSRF_COOKIE_PREFIX}-{_ui_cookie_namespace(resolved_origin)}"


def is_valid_ui_origin(submitted: str, expected: str | None = None) -> bool:
    """Return whether a submitted browser origin matches an expected origin."""
    if not submitted:
        return False
    try:
        normalized = canonical_ui_origin(submitted)
        expected_origin = (
            ui_origin() if expected is None else canonical_ui_origin(expected)
        )
    except UnicodeError, ValueError:
        return False
    return hmac.compare_digest(normalized, expected_origin)


def _csrf_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_valid_ui_session_binding_token(token: str) -> bool:
    """Return whether an origin-scoped browser binding token is well formed."""
    if (
        not _UI_SESSION_BINDING_MIN_LENGTH
        <= len(token)
        <= _UI_SESSION_BINDING_MAX_LENGTH
    ):
        return False
    return all(
        character.isascii() and (character.isalnum() or character in "-_")
        for character in token
    )


def _binding_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class BrowserSessionUnavailable(jwt.InvalidTokenError):
    """Durable browser session state could not be checked."""


def _first_party_approval(client_id: str, origin: str) -> int | None:
    """Require the current approved native browser client and its exact callback."""
    expected = origin + get_control_config().ui_path + "/callback"
    state = oauth_state()
    with state.client_lock:
        state.require_open()
        client = state.clients.get(client_id)
        if (
            client is None
            or client.client_name != "Workgate WebUI"
            or client.redirect_uris != [expected]
            or client.approved_at is None
        ):
            return None
        return client.approved_at


def _renewable_store() -> WebAuthStore:
    return WebAuthStore(oauth_state().state_store)


def _check_renewable_grant(claims: dict[str, Any], origin: str) -> str:
    identity = claims.get("jti")
    approval = claims.get("renewable_approved_at")
    client_id = claims.get("client_id")
    if (
        not isinstance(identity, str)
        or not identity.isascii()
        or not 32 <= len(identity) <= 128
        or type(approval) is not int
        or not isinstance(client_id, str)
        or _first_party_approval(client_id, origin) != approval
    ):
        raise jwt.InvalidTokenError(
            "Browser session approval is no longer valid"
        )
    return identity


def issue_ui_session(
    claims: dict[str, Any],
    binding_token: str,
    origin: str | None = None,
    *,
    first_party_redirect: str | None = None,
) -> tuple[str, str, int | None]:
    """Issue a signed WebUI session token and its double-submit CSRF value."""
    if not is_valid_ui_session_binding_token(binding_token):
        raise ValueError("Invalid WebUI session binding token")
    settings = get_control_config()
    now = int(time.time())
    configured_expiry = now + (
        settings.oauth_access_token_ttl_s
        if settings.oauth_access_token_ttl_s > 0
        else UI_SESSION_UNBOUNDED_SOURCE_TTL_S
    )
    source_expiry_value = claims.get("exp")
    source_expiry = (
        int(source_expiry_value)
        if isinstance(source_expiry_value, int | float)
        and not isinstance(source_expiry_value, bool)
        else None
    )
    expires_at = min(
        configured_expiry,
        source_expiry if source_expiry is not None else configured_expiry,
    )
    if expires_at <= now:
        raise jwt.ExpiredSignatureError("OAuth bearer has expired")

    csrf_token = secrets.token_urlsafe(32)
    payload: dict[str, Any] = {
        "iss": issuer_url(),
        "sub": str(claims.get("sub") or "local-user"),
        "aud": ui_session_audience(origin),
        "iat": now,
        "jti": secrets.token_urlsafe(24),
        "client_id": str(claims.get("client_id") or "human-ui"),
        "scope": str(claims.get("scope") or ""),
        "token_use": UI_SESSION_TOKEN_USE,
        "csrf_sha256": _csrf_digest(csrf_token),
        "binding_sha256": _binding_digest(binding_token),
    }
    # Only the successful PKCE code exchange supplies this callback. A pasted
    # external bearer never gains a renewable grant, even for the same client.
    resolved_origin = (
        ui_origin() if origin is None else canonical_ui_origin(origin)
    )
    if first_party_redirect == resolved_origin + settings.ui_path + "/callback":
        approval = _first_party_approval(payload["client_id"], resolved_origin)
        if approval is not None:
            expires_at = now + SESSION_TTL
            payload["renewable_approved_at"] = approval
            _renewable_store().issue(payload["jti"], expires_at)
    max_age = expires_at - now
    payload["exp"] = expires_at
    token = jwt.encode(payload, _session_signing_key(), algorithm="HS256")
    return token, csrf_token, max_age


def validate_ui_session(
    token: str,
    binding_token: str,
    origin: str | None = None,
) -> dict[str, Any]:
    """Decode and validate a purpose-isolated WebUI session token."""
    claims = jwt.decode(
        token,
        _session_signing_key(),
        algorithms=["HS256"],
        audience=ui_session_audience(origin),
        issuer=issuer_url(),
        options={
            "require": [
                "iat",
                "exp",
                "aud",
                "iss",
                "sub",
                "client_id",
                "scope",
                "token_use",
                "csrf_sha256",
                "binding_sha256",
            ]
        },
    )
    if claims.get("token_use") != UI_SESSION_TOKEN_USE:
        raise jwt.InvalidTokenError("Invalid WebUI session token use")
    if not is_valid_ui_session_binding_token(binding_token):
        raise jwt.InvalidTokenError("Invalid WebUI session binding")
    expected_binding = str(claims.get("binding_sha256") or "")
    if not expected_binding or not hmac.compare_digest(
        _binding_digest(binding_token), expected_binding
    ):
        raise jwt.InvalidTokenError("Invalid WebUI session binding")
    if "renewable_approved_at" in claims:
        resolved_origin = (
            ui_origin() if origin is None else canonical_ui_origin(origin)
        )
        try:
            identity = _check_renewable_grant(claims, resolved_origin)
            if _renewable_store().session(identity) is None:
                raise jwt.InvalidTokenError(
                    "Browser session expired or revoked"
                )
        except (OSError, ValueError, RuntimeError) as exc:
            raise BrowserSessionUnavailable(
                "Browser session unavailable"
            ) from exc
    return claims


def renew_ui_session(
    claims: dict[str, Any], origin: str
) -> tuple[str, int] | None:
    """Renew an already validated first-party cookie without changing its identity."""
    if "renewable_approved_at" not in claims:
        return None
    identity = _check_renewable_grant(claims, origin)
    expires_at = _renewable_store().renew(identity)
    if expires_at is None:
        raise jwt.InvalidTokenError("Browser session expired or revoked")
    token = jwt.encode(
        {**claims, "exp": expires_at}, _session_signing_key(), algorithm="HS256"
    )
    return token, expires_at - int(time.time())


def revoke_ui_session(claims: dict[str, Any]) -> None:
    if "renewable_approved_at" in claims:
        _renewable_store().revoke(claims["jti"])


def has_valid_ui_csrf_tokens(
    cookie_token: str,
    header_token: str,
    claims: dict[str, Any],
) -> bool:
    """Return whether double-submit CSRF values match signed session claims."""
    if not cookie_token or not header_token:
        return False
    if not hmac.compare_digest(cookie_token, header_token):
        return False
    expected_digest = str(claims.get("csrf_sha256") or "")
    return bool(expected_digest) and hmac.compare_digest(
        _csrf_digest(cookie_token), expected_digest
    )
