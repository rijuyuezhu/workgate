"""Controller-owned channel administration and credential-safe discovery."""

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from workgate_chat.hosted_chat.provider_plugins.routes import (
    handle_plugin_request,
)
from workgate_chat.hosted_chat.providers.model_discovery import (
    CatalogUnavailable,
    discover_models,
    refresh_model_channel,
    save_discovered,
)
from workgate_chat.hosted_chat.providers.provider_profiles import (
    ChannelConflict,
    ProviderRepository,
)
from workgate_chat.hosted_chat.storage.credential_cipher import CredentialCipher
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_control.control.runtime import ControlRuntime
from workgate_control.oauth.core.scopes import SCOPE_SHELL_WRITE
from workgate_control.ui.http.routes import UI_API_PREFIX

from ..plugin_state import generation_supervisor
from . import _HEADERS, _principal

_PREFIX = UI_API_PREFIX + "/chat/providers"


def hosted_chat_provider_routes(runtime: ControlRuntime) -> list[Route]:
    def _manage_context(request: Request):
        principal = _principal(runtime, request)
        principal.check()
        database = SQLiteDatabase(runtime.config.state_dir)
        repo = ProviderRepository(database, CredentialCipher(database))
        can_manage = (
            principal.owner == "local-user"
            and SCOPE_SHELL_WRITE in principal.scopes
        )
        return principal, repo, can_manage

    async def plugins(request: Request):
        try:
            payload = await request.json() if request.method != "GET" else None
            _principal_obj, repo, can_manage = _manage_context(request)
            if not can_manage:
                raise PermissionError("Controller administration required")
            return await handle_plugin_request(
                repo,
                runtime.config.state_dir,
                method=request.method,
                body=payload,
                headers=_HEADERS,
            )
        except HTTPException as error:
            return JSONResponse(
                {"detail": error.detail, "error": error.detail},
                status_code=error.status_code,
                headers=_HEADERS,
            )
        except PermissionError:
            return JSONResponse(
                {"error": "Provider operation denied"},
                status_code=403,
                headers=_HEADERS,
            )
        except ValueError, TypeError:
            return JSONResponse(
                {"error": "Invalid provider request"},
                status_code=400,
                headers=_HEADERS,
            )

    async def handle(request: Request):
        try:
            payload = await request.json() if request.method != "GET" else None
            principal, repo, can_manage = _manage_context(request)
            if request.method == "GET":
                return JSONResponse(
                    {**repo.public_profiles(), "canManage": can_manage},
                    headers=_HEADERS,
                )

            def check():
                principal.check()
                if not can_manage:
                    raise PermissionError("Controller administration required")

            check()
            if not isinstance(payload, dict):
                raise ValueError("Invalid provider request")
            operation = request.path_params.get("operation")
            if operation == "discover":
                result = await discover_models(repo, payload)
                check()
            elif operation == "refresh":
                if set(payload) != {"channel"} or not isinstance(
                    payload["channel"], str
                ):
                    raise ValueError("Invalid channel")
                result = await refresh_model_channel(
                    repo, payload["channel"], check=check
                )
            elif operation is None and request.method == "PUT":
                result = await save_discovered(repo, payload, check=check)
            elif operation is None and request.method == "DELETE":
                if not set(payload) <= {"name", "legacy_provider", "force"}:
                    raise ValueError("Invalid channel deletion")
                result = repo.delete(**payload)
                generation_supervisor(runtime).wake_cleanup()
            else:
                raise KeyError("Unknown provider operation")
            return JSONResponse(result, headers=_HEADERS)
        except ChannelConflict as error:
            return JSONResponse(
                {
                    "error": "channel_conflict",
                    "message": str(error),
                    "can_force": error.can_force,
                },
                status_code=409,
                headers=_HEADERS,
            )
        except CatalogUnavailable as error:
            return JSONResponse(
                {"error": "catalog_unavailable", "message": str(error)},
                status_code=502,
                headers=_HEADERS,
            )
        except PermissionError:
            return JSONResponse(
                {"error": "Provider operation denied"},
                status_code=403,
                headers=_HEADERS,
            )
        except KeyError:
            return JSONResponse(
                {"error": "Provider resource not found"},
                status_code=404,
                headers=_HEADERS,
            )
        except ValueError:
            return JSONResponse(
                {"error": "Invalid provider request"},
                status_code=400,
                headers=_HEADERS,
            )

    return [
        Route(_PREFIX, handle, methods=["GET", "PUT", "DELETE"]),
        Route(_PREFIX + "/plugins", plugins, methods=["GET", "POST"]),
        Route(_PREFIX + "/{operation}", handle, methods=["POST"]),
    ]
