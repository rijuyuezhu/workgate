"""Tests for OAuth resource audience aliases and rotating refresh grants."""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from workgate_control.oauth.core import refresh_store
from workgate_control.oauth.core.state import build_oauth_state, use_oauth_state
from workgate_control.oauth.core.urls import (
    canonical_resource,
    resource_aliases,
)
from workgate_control.oauth.http.routes import oauth_public_routes
from workgate_control.oauth.protocol.token_codec import (
    issue_access_token,
    validate_bearer_token,
)
from workgate_core.config.settings import clear_settings_cache


def _s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _configure_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    *,
    base_url: str = "https://workgate.example.com",
    oauth_resource: str | None = None,
    access_ttl_s: int = 0,
) -> None:
    monkeypatch.setenv("WORKGATE_BASE_URL", base_url)
    monkeypatch.setenv("WORKGATE_AUTH_MODE", "oauth")
    monkeypatch.setenv("WORKGATE_OAUTH_ADMIN_PIN", "1234")
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("WORKGATE_OAUTH_ACCESS_TOKEN_TTL_S", str(access_ttl_s))
    if oauth_resource is None:
        monkeypatch.delenv("WORKGATE_OAUTH_RESOURCE", raising=False)
    else:
        monkeypatch.setenv("WORKGATE_OAUTH_RESOURCE", oauth_resource)
    clear_settings_cache()


def _oauth_app() -> Starlette:
    return Starlette(routes=oauth_public_routes())


def _authorize_and_exchange(
    client: TestClient,
    *,
    authorize_resource: str | None = "https://workgate.example.com/mcp",
    token_resource: str | None = "https://workgate.example.com/mcp",
    scope: str = "shell:read shell:execute",
) -> tuple[str, dict[str, object]]:
    reg = client.post(
        "/oauth/register",
        json={
            "client_name": "Connector",
            "redirect_uris": ["https://client.example/callback"],
        },
    )
    assert reg.status_code in {200, 201}
    reg_payload = reg.json()
    assert reg_payload["grant_types"] == ["authorization_code", "refresh_token"]
    client_id = reg_payload["client_id"]

    verifier = "v" * 64
    auth_data: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://client.example/callback",
        "scope": scope,
        "code_challenge": _s256_challenge(verifier),
        "code_challenge_method": "S256",
        "pin": "1234",
    }
    if authorize_resource is not None:
        auth_data["resource"] = authorize_resource
    auth = client.post(
        "/oauth/authorize", data=auth_data, follow_redirects=False
    )
    assert auth.status_code == 302
    code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]

    token_data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": "https://client.example/callback",
        "code_verifier": verifier,
    }
    if token_resource is not None:
        token_data["resource"] = token_resource
    token_resp = client.post("/oauth/token", data=token_data)
    assert token_resp.status_code == 200
    assert token_resp.headers["cache-control"] == "no-store"
    assert token_resp.headers["pragma"] == "no-cache"
    return client_id, token_resp.json()


def test_resource_aliases_and_legacy_audience_validation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_env(monkeypatch, tmp_path)
    state = build_oauth_state(tmp_path / "state")
    state.start()
    with use_oauth_state(state):
        aliases = resource_aliases()
        assert set(aliases) == {
            "https://workgate.example.com",
            "https://workgate.example.com/",
            "https://workgate.example.com/mcp",
            "https://workgate.example.com/mcp/",
        }
        assert (
            canonical_resource("https://workgate.example.com")
            == "https://workgate.example.com/mcp"
        )
        assert (
            canonical_resource("https://workgate.example.com/mcp/")
            == "https://workgate.example.com/mcp"
        )
        assert canonical_resource("https://other.example.com/mcp") is None

        # Legacy token signed with root audience still validates.
        legacy = issue_access_token(
            client_id="legacy-client",
            scope="shell:read",
            resource="https://workgate.example.com",
        )
        claims = validate_bearer_token(legacy)
        assert claims["aud"] == "https://workgate.example.com"
        assert "exp" not in claims

        client = TestClient(_oauth_app())
        assert (
            client.get("/.well-known/oauth-protected-resource").status_code
            == 200
        )
        assert (
            client.get("/.well-known/oauth-protected-resource/mcp").status_code
            == 200
        )
        assert (
            client.get(
                "/.well-known/oauth-protected-resource/other"
            ).status_code
            == 404
        )
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["grant_types_supported"] == [
            "authorization_code",
            "refresh_token",
        ]
        assert meta["revocation_endpoint"] == (
            "https://workgate.example.com/oauth/revoke"
        )
        assert meta["revocation_endpoint_auth_methods_supported"] == ["none"]


def test_custom_oauth_resource_is_not_wildcard(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_env(
        monkeypatch,
        tmp_path,
        oauth_resource="https://api.example.com/custom",
    )
    assert set(resource_aliases()) == {
        "https://api.example.com/custom",
        "https://api.example.com/custom/",
    }
    assert canonical_resource("https://workgate.example.com") is None
    assert canonical_resource("https://workgate.example.com/mcp") is None
    assert (
        canonical_resource("https://api.example.com/custom/")
        == "https://api.example.com/custom"
    )
    client = TestClient(_oauth_app())
    assert (
        client.get("/.well-known/oauth-protected-resource/custom").status_code
        == 200
    )
    assert (
        client.get("/.well-known/oauth-protected-resource").status_code == 404
    )


def test_refresh_token_rotation_persistence_and_replay_revocation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_env(monkeypatch, tmp_path, access_ttl_s=0)
    state = build_oauth_state(tmp_path / "state")
    state.start()
    client = TestClient(_oauth_app())

    with use_oauth_state(state):
        client_id, initial = _authorize_and_exchange(
            client,
            authorize_resource="https://workgate.example.com/",
            token_resource="https://workgate.example.com",
        )
        assert initial["expires_in"] == 3600
        refresh_1 = initial["refresh_token"]
        assert isinstance(refresh_1, str)
        claims_1 = validate_bearer_token(str(initial["access_token"]))
        assert claims_1["aud"] == "https://workgate.example.com/mcp"
        assert claims_1["exp"] - claims_1["iat"] == 3600

    # Simulate control restart with a fresh OAuthState backed by the same state_dir.
    restarted = build_oauth_state(tmp_path / "state")
    restarted.start()
    with use_oauth_state(restarted):
        rotated_resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_1,
                "client_id": client_id,
                "resource": "https://workgate.example.com/",
                "scope": "shell:read",
            },
        )
        assert rotated_resp.status_code == 200
        rotated = rotated_resp.json()
        refresh_2 = rotated["refresh_token"]
        assert refresh_2 != refresh_1
        assert rotated["scope"] == "shell:read"
        assert rotated["expires_in"] == 3600

        # Invalid scope expansion fails without rotating.
        bad_scope = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_2,
                "client_id": client_id,
                "scope": "shell:read shell:write",
            },
        )
        assert bad_scope.status_code == 400
        assert bad_scope.json()["error"] == "invalid_scope"

        # Invalid resource target fails with invalid_target.
        bad_target = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_2,
                "client_id": client_id,
                "resource": "https://evil.example.com/mcp",
            },
        )
        assert bad_target.status_code == 400
        assert bad_target.json()["error"] == "invalid_target"

        # Wrong client_id fails with invalid_grant.
        wrong_client = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_2,
                "client_id": "other-client",
            },
        )
        assert wrong_client.status_code == 400
        assert wrong_client.json()["error"] == "invalid_grant"

        # Replaying superseded refresh_1 revokes the entire grant family.
        replay = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_1,
                "client_id": client_id,
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # Now refresh_2 is also revoked.
        after_replay = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_2,
                "client_id": client_id,
            },
        )
        assert after_replay.status_code == 400
        assert after_replay.json()["error"] == "invalid_grant"


def test_oauth_revoke_endpoint_and_capacity_limit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_env(monkeypatch, tmp_path)
    state = build_oauth_state(tmp_path / "state")
    state.start()
    client = TestClient(_oauth_app())

    with use_oauth_state(state):
        client_id, initial = _authorize_and_exchange(client)
        refresh_token = str(initial["refresh_token"])

        # Wrong client_id does not revoke the family.
        noop_revoke = client.post(
            "/oauth/revoke",
            data={"token": refresh_token, "client_id": "wrong-client"},
        )
        assert noop_revoke.status_code == 200
        assert noop_revoke.json() == {}

        # Matching client_id revokes the family.
        ok_revoke = client.post(
            "/oauth/revoke",
            data={"token": refresh_token, "client_id": client_id},
        )
        assert ok_revoke.status_code == 200
        assert ok_revoke.json() == {}

        after_revoke = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
        )
        assert after_revoke.status_code == 400
        assert after_revoke.json()["error"] == "invalid_grant"

        # Capacity limit returns 503 temporarily_unavailable.
        monkeypatch.setattr(refresh_store, "MAX_REFRESH_GRANTS", 0)
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "Connector2",
                "redirect_uris": ["https://client.example/callback"],
            },
        ).json()
        verifier = "w" * 64
        auth = client.post(
            "/oauth/authorize",
            data={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": "https://client.example/callback",
                "resource": "https://workgate.example.com/mcp",
                "code_challenge": _s256_challenge(verifier),
                "code_challenge_method": "S256",
                "pin": "1234",
            },
            follow_redirects=False,
        )
        code = parse_qs(urlparse(auth.headers["location"]).query)["code"][0]
        full = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": "https://client.example/callback",
                "resource": "https://workgate.example.com/mcp",
                "code_verifier": verifier,
            },
        )
        assert full.status_code == 503
        assert full.json()["error"] == "temporarily_unavailable"

        # Expired refresh grants are pruned on read.
        monkeypatch.setattr(refresh_store, "MAX_REFRESH_GRANTS", 4_096)
        expired_token = refresh_store.issue_refresh_grant(
            state.state_store,
            client_id=client_id,
            scope="shell:read",
            resource="https://workgate.example.com/mcp",
            now=int(time.time()) - refresh_store.REFRESH_IDLE_TTL_S - 10,
        )
        assert expired_token is not None
        expired_resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": expired_token,
                "client_id": client_id,
            },
        )
        assert expired_resp.status_code == 400
        assert expired_resp.json()["error"] == "invalid_grant"


def test_token_endpoint_omits_optional_fields_when_none(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workgate_control.oauth.core.service import TokenResponse
    from workgate_control.oauth.http import tokens as tokens_http

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        tokens_http,
        "exchange_authorization_code",
        lambda _req: TokenResponse(
            access_token="tok",
            token_type="Bearer",
            scope="shell:read",
            expires_in=None,
            refresh_token=None,
        ),
    )
    client = TestClient(_oauth_app())
    resp = client.post(
        "/oauth/token", data={"grant_type": "authorization_code", "code": "c"}
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "access_token": "tok",
        "token_type": "Bearer",
        "scope": "shell:read",
    }
