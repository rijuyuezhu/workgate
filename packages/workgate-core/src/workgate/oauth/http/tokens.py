"""OAuth token endpoint route."""

from authlib.oauth2.rfc6749.errors import OAuth2Error
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..core.service import exchange_authorization_code, revoke_token
from .requests import parse_revocation_request, parse_token_request
from .responses import oauth_error, oauth_json


async def token_endpoint(request: Request) -> JSONResponse:
    """Exchange an authorization code or refresh token after grant checks."""
    try:
        token_request = await parse_token_request(request)
        token_response = exchange_authorization_code(token_request)
    except OAuth2Error as exc:
        return oauth_error(exc)

    body: dict[str, object] = {
        "access_token": token_response.access_token,
        "token_type": token_response.token_type,
        "scope": token_response.scope,
    }
    if token_response.expires_in is not None:
        body["expires_in"] = token_response.expires_in
    if token_response.refresh_token is not None:
        body["refresh_token"] = token_response.refresh_token
    return oauth_json(body)


async def revoke_endpoint(request: Request) -> JSONResponse:
    """Revoke one OAuth refresh token family (RFC 7009)."""
    revocation_request = await parse_revocation_request(request)
    revoke_token(revocation_request)
    return oauth_json({})
