"""ASGI middleware for OAuth-protected HTTP and MCP requests."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import jwt
from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from ..core.context import bind_oauth_claims, reset_oauth_claims
from .auth import request_authentication_is_bypassed, verify_request


@dataclass(frozen=True, slots=True)
class BrowserSessionAuthenticator:
    """Injected WebUI cookie/CSRF hooks so L1 oauth never imports L2 ui."""

    is_ui_api_path: Callable[[str], bool]
    session_claims: Callable[[Request], dict[str, object] | None]
    has_valid_csrf: Callable[[Request, dict[str, object]], bool]


def _public_route_matches(route: BaseRoute, scope: Scope) -> bool:
    """Return whether a configured public route fully matches the request scope."""
    match, _ = route.matches(scope)
    return match is Match.FULL


class AuthMiddleware:
    """ASGI middleware for OAuth bearer verification."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        public_routes: Iterable[BaseRoute] = (),
        browser_auth: BrowserSessionAuthenticator | None = None,
    ) -> None:
        self.app = app
        self._public_routes = tuple(public_routes)
        self._browser_auth = browser_auth

    def _is_public_scope(self, scope: Scope) -> bool:
        """Return whether a request scope is served by a configured public route."""
        return any(
            _public_route_matches(route, scope) for route in self._public_routes
        )

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Apply public-route bypasses and bearer verification."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if self._is_public_scope(scope):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        browser_auth = self._browser_auth
        ui_request = (
            browser_auth.is_ui_api_path(str(scope.get("path") or ""))
            if browser_auth is not None
            else False
        )
        claims = None
        if (
            browser_auth is not None
            and ui_request
            and not request_authentication_is_bypassed(request)
            and "authorization" not in request.headers
        ):
            try:
                claims = browser_auth.session_claims(request)
            except jwt.PyJWTError:
                response = JSONResponse(
                    {"detail": "Invalid WebUI session"}, status_code=401
                )
                await response(scope, receive, send)
                return
            if claims is not None and not browser_auth.has_valid_csrf(
                request, claims
            ):
                response = JSONResponse(
                    {"detail": "WebUI CSRF validation failed"},
                    status_code=403,
                )
                await response(scope, receive, send)
                return

        if claims is None:
            try:
                claims = verify_request(request)
            except HTTPException as exc:
                response = JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers=exc.headers or {},
                )
                await response(scope, receive, send)
                return

        claims_token = bind_oauth_claims(claims)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_oauth_claims(claims_token)
