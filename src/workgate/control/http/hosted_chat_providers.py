"""Controller-owned channel administration and credential-safe discovery."""

import asyncio
import ipaddress
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ...hosted_chat.account_credentials import host_id, save_account, unseal
from ...hosted_chat.credential_cipher import CredentialCipher
from ...hosted_chat.database import SQLiteDatabase
from ...hosted_chat.model_discovery import (
    CatalogUnavailable,
    discover_models,
    refresh_model_channel,
    save_discovered,
)
from ...hosted_chat.model_oauth import TTL as OAUTH_TTL
from ...hosted_chat.model_oauth import adapter, loopback
from ...hosted_chat.provider_profiles import (
    ChannelConflict,
    ProviderRepository,
    _validate,
)
from ...oauth.core.scopes import SCOPE_SHELL_WRITE
from ...ui.http.routes import UI_API_PREFIX
from ..runtime import ControlRuntime
from .hosted_chat import _HEADERS, _principal

_PREFIX = UI_API_PREFIX + "/chat/providers"
_OAUTH_FLOWS: dict[str, dict[str, Any]] = {}


def _is_loopback_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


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

    async def oauth_start(request: Request):
        try:
            payload = await request.json()
            principal, repo, can_manage = _manage_context(request)
            if not can_manage:
                raise PermissionError("Controller administration required")
            if not isinstance(payload, dict):
                raise ValueError("Invalid provider request")
            host = request.url.hostname or ""
            local = _is_loopback_host(host)
            manual = not local or payload.get("manual") is True
            if not local and request.url.scheme != "https":
                public_url = (
                    getattr(runtime.config, "public_base_url", None) or ""
                )
                if urlsplit(public_url).scheme != "https":
                    return JSONResponse(
                        {
                            "error": "Remote account authorization requires HTTPS"
                        },
                        status_code=400,
                        headers=_HEADERS,
                    )
            auth = adapter(str(payload.get("method") or ""))
            name = payload.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Channel name is required")
            _validate(
                {
                    "name": name,
                    "provider": auth.protocol,
                    "base_url": auth.base_url,
                    "models": [],
                    "auto_discover": True,
                }
            )
            previous: dict[str, Any] = {}
            original: dict[str, Any] | None = None
            if payload.get("reauthorize") is True:
                original = repo.profile(name, effective=False)
                if original.get("auth_method") != auth.id:
                    raise ValueError("Invalid account channel")
                previous = unseal(repo, original)
            else:
                try:
                    repo.profile(name, effective=False)
                except ValueError:
                    pass
                else:
                    raise ValueError("Channel name already exists")
            now = time.monotonic()
            for fid, flow in list(_OAUTH_FLOWS.items()):
                if flow["expires"] < now:
                    flow["task"].cancel()
                    del _OAUTH_FLOWS[fid]
            if any(
                flow.get("channel") == name.casefold()
                and not flow["task"].done()
                for flow in _OAUTH_FLOWS.values()
            ):
                raise ValueError(
                    "An authorization for this channel is already pending"
                )
            if len(_OAUTH_FLOWS) >= 16:
                raise ValueError("Too many pending account authorizations")
            url, complete, submit, close = await loopback(
                auth, host_id(repo), previous
            )
            flow_id = secrets.token_urlsafe(32)

            async def finish():
                try:
                    credentials = await complete()
                    await save_account(
                        repo, auth.id, name, credentials, original=original
                    )
                    return {"status": "complete", "name": name}
                except TimeoutError:
                    return {
                        "status": "error",
                        "error": "Authorization expired; try again",
                    }
                except Exception:
                    return {
                        "status": "error",
                        "error": "Authorization or model discovery failed; try again",
                    }

            task = asyncio.create_task(finish())
            task.add_done_callback(lambda _: close())
            _OAUTH_FLOWS[flow_id] = {
                "owner": principal.owner,
                "expires": time.monotonic() + OAUTH_TTL + 60,
                "task": task,
                "submit": submit,
                "channel": name.casefold(),
            }
            return JSONResponse(
                {"flow": flow_id, "authorization_url": url, "manual": manual},
                headers=_HEADERS,
            )
        except PermissionError:
            return JSONResponse(
                {"error": "Provider operation denied"},
                status_code=403,
                headers=_HEADERS,
            )
        except (ValueError, TypeError) as error:
            return JSONResponse(
                {"error": str(error)}, status_code=400, headers=_HEADERS
            )

    async def oauth_status(request: Request):
        try:
            principal, _repo, can_manage = _manage_context(request)
            if not can_manage:
                raise PermissionError("Controller administration required")
            flow_id = request.query_params.get("flow") or ""
            flow = _OAUTH_FLOWS.get(flow_id)
            if not flow or flow["owner"] != principal.owner:
                return JSONResponse(
                    {"error": "Authorization attempt not found"},
                    status_code=404,
                    headers=_HEADERS,
                )
            task = flow["task"]
            if flow["expires"] <= time.monotonic():
                task.cancel()
                del _OAUTH_FLOWS[flow_id]
                return JSONResponse(
                    {"error": "Authorization expired; start again"},
                    status_code=410,
                    headers=_HEADERS,
                )
            if request.method == "POST":
                if task.done() or not flow.get("submit"):
                    return JSONResponse(
                        {
                            "error": "Authorization is no longer awaiting a manual callback"
                        },
                        status_code=409,
                        headers=_HEADERS,
                    )
                payload = await request.json()
                raw = (
                    payload.get("callback_url")
                    if isinstance(payload, dict)
                    else None
                )
                if not isinstance(raw, str):
                    raise ValueError("Invalid callback URL")
                flow["submit"](raw)
                return JSONResponse({"status": "pending"}, headers=_HEADERS)
            if request.method == "DELETE":
                task.cancel()
                del _OAUTH_FLOWS[flow_id]
                return JSONResponse({"status": "cancelled"}, headers=_HEADERS)
            result = (
                task.result()
                if task.done() and not task.cancelled()
                else {"status": "pending"}
            )
            return JSONResponse(result, headers=_HEADERS)
        except PermissionError:
            return JSONResponse(
                {"error": "Provider operation denied"},
                status_code=403,
                headers=_HEADERS,
            )
        except (ValueError, TypeError) as error:
            return JSONResponse(
                {"error": str(error)}, status_code=400, headers=_HEADERS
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
                runtime.generation_supervisor.wake_cleanup()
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
        Route(_PREFIX + "/oauth/start", oauth_start, methods=["POST"]),
        Route(
            _PREFIX + "/oauth/status",
            oauth_status,
            methods=["GET", "POST", "DELETE"],
        ),
        Route(_PREFIX + "/{operation}", handle, methods=["POST"]),
    ]
