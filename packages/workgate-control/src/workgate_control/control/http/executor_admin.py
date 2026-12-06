"""Authenticated owner administration for final executors and pairing."""

import asyncio
import uuid
from typing import Any, Literal, cast

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route

from workgate_control.oauth.core.context import (
    MissingOAuthScopeError,
    require_oauth_scopes,
)
from workgate_control.oauth.core.scopes import (
    SCOPE_EXECUTOR_USE,
    SCOPE_SHELL_WRITE,
)
from workgate_core.agent_bridge.auth import credential_store_key, oauth_status
from workgate_core.agent_bridge.auth_management import manage_mcp_auth
from workgate_core.agent_bridge.auth_store import AgentAuthStore
from workgate_core.agent_bridge.cli import revoke_stored_oauth
from workgate_core.agent_bridge.diagnostics import manifest_diagnostics
from workgate_core.agent_bridge.management import (
    ManagedMcpConfig,
    manage_mcp_manifest,
    test_mcp_connection,
)
from workgate_core.agent_bridge.skill_management import manage_skill
from workgate_core.agent_bridge.state import load_agent_manifest
from workgate_core.audit import audit
from workgate_protocol.protocol.pairing import PairApprovalRequest

from ..executor_transport import (
    ExecutorTransportError,
    abandoned_command_was_offered,
)
from ..executors import ControlExecutorFleetService, ExecutorNotFoundError
from ..pairing import (
    ExecutorPairingError,
    ExecutorPairingService,
    PairingAttemptView,
)
from ..transfers.peer_links import LinkProbeBusy


class _IntegrationMoveBody(BaseModel):
    """Source identity stays fixed; edited config and target are applied together."""

    model_config = ConfigDict(extra="forbid")

    owner: Literal["control", "executor"]
    executor_id: str | None = Field(default=None, max_length=128)
    destination_owner: Literal["control", "executor"]
    destination_executor_id: str | None = Field(default=None, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=64, max_length=64)
    config: ManagedMcpConfig


class _SkillMoveBody(BaseModel):
    """Move a managed Skill using the existing Owner selector and Apply."""

    model_config = ConfigDict(extra="forbid")

    owner: Literal["control", "executor"]
    executor_id: str | None = Field(default=None, max_length=128)
    destination_owner: Literal["control", "executor"]
    destination_executor_id: str | None = Field(default=None, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=64, max_length=64)
    content: str = Field(min_length=1, max_length=131072)


class _SkillFileBody(BaseModel):
    """One file under the chosen Executor-managed Skill, never a source root."""

    model_config = ConfigDict(extra="forbid")

    executor_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    action: Literal["list", "get", "create", "update", "delete"]
    path: str | None = Field(default=None, max_length=4096)
    content: str | None = Field(default=None, max_length=131072)
    expected_revision: str | None = Field(
        default=None, min_length=64, max_length=64
    )


class _IntegrationAuthBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: Literal["control", "executor"]
    name: str = Field(min_length=1, max_length=128)
    action: Literal["set_secret", "delete_secret", "clear_oauth", "logout"]
    executor_id: str | None = Field(default=None, max_length=128)
    secret_name: str | None = Field(default=None, max_length=128)
    secret_value: str | None = Field(default=None, max_length=65_536)


class _IntegrationTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: Literal["control", "executor"]
    name: str = Field(min_length=1, max_length=128)
    executor_id: str | None = Field(default=None, max_length=128)


class _IntegrationMutationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: str
    kind: str
    action: str
    executor_id: str | None = Field(default=None, max_length=128)
    name: str | None = Field(default=None, max_length=128)
    config: dict[str, Any] | None = None
    content: str | None = Field(default=None, max_length=131_072)
    expected_revision: str | None = Field(
        default=None, min_length=64, max_length=64
    )


class _PeerLinkProbeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_executor_id: str = Field(min_length=1, max_length=128)
    destination_executor_id: str = Field(min_length=1, max_length=128)


class _RenameExecutorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executor_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80)


class _RevokeExecutorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executor_id: str = Field(min_length=1, max_length=128)


def _json_ok(data: Any = None, message: str = "") -> JSONResponse:
    return JSONResponse(
        {"ok": True, "message": message, "data": data},
        headers={"Cache-Control": "no-store"},
    )


def _json_error(error: str, message: str, *, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error, "message": message},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _remote_write_may_have_run(exc: BaseException) -> bool:
    """Treat an unknown RPC outcome as committed; only queued is definitely safe."""
    if abandoned_command_was_offered(exc):
        return True
    # The transport can positively reject an operation before offering it.
    if isinstance(exc, ExecutorTransportError):
        return False
    return (
        getattr(exc, "delivery_state", None) != "queued"
        and getattr(exc, "_workgate_executor_delivery_state", None) != "queued"
    )


def _require_executor_admin_scope() -> None:
    try:
        require_oauth_scopes((SCOPE_EXECUTOR_USE,))
    except MissingOAuthScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _normalize_user_code(value: str | None) -> str:
    return (value or "").strip().upper()


def _pairing_view(view: PairingAttemptView) -> dict[str, Any]:
    return {
        "user_code": view.user_code,
        "requested_name": view.requested_name,
        "existing_executor_id": view.existing_executor_id,
        "metadata": view.metadata.model_dump(mode="json"),
        "expires_in": view.expires_in,
        "status": view.status,
        "executor_id": view.executor_id,
        "name": view.name,
    }


def executor_admin_routes(
    fleet: ControlExecutorFleetService,
    pairing: ExecutorPairingService,
    *,
    api_prefix: str,
) -> list[BaseRoute]:
    """Return owner-authenticated final executor administration routes."""

    async def pair(request: Request) -> Response:
        _require_executor_admin_scope()
        try:
            if request.method == "GET":
                code = _normalize_user_code(request.query_params.get("code"))
                if not code:
                    return _json_error(
                        "PairingCodeRequired",
                        "Pairing user code is required",
                        status_code=400,
                    )
                view = await pairing.lookup_user_code(code)
                return _json_ok(_pairing_view(view))

            raw = await request.json()
            approval = PairApprovalRequest.model_validate(raw)
            view = await pairing.decide(approval)
            audit(
                "executor_pairing_decided",
                decision=approval.decision.value,
                executor_id=view.executor_id,
                name=view.name,
                replacement=approval.replace_executor_id is not None,
            )
            return _json_ok(_pairing_view(view), "Pairing decision recorded")
        except ExecutorPairingError as exc:
            return _json_error(
                exc.error.code.value,
                exc.error.message,
                status_code=404
                if exc.error.code.value
                in {"pairing_required", "pairing_expired"}
                else 409,
            )
        except ValidationError as exc:
            return _json_error(
                "InvalidPairingDecision", str(exc), status_code=400
            )
        except TypeError, ValueError:
            return _json_error(
                "InvalidPairingDecision",
                "Pairing decision body is invalid",
                status_code=400,
            )

    async def executors(_request: Request) -> Response:
        _require_executor_admin_scope()
        result = await fleet.list()
        return _json_ok(
            {
                "executors": [
                    entry.model_dump(mode="json") for entry in result.executors
                ],
                "session_capacity": None
                if result.session_capacity is None
                else result.session_capacity.model_dump(mode="json"),
                "bootstrap": None
                if result.bootstrap is None
                else result.bootstrap.model_dump(mode="json"),
            }
        )

    async def peer_link(request: Request) -> Response:
        """Read cached pair evidence or explicitly initiate a bounded probe."""
        try:
            require_oauth_scopes(
                (SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE)
                if request.method == "POST"
                else (SCOPE_EXECUTOR_USE,)
            )
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            params = (
                dict(request.query_params)
                if request.method == "GET"
                else await request.json()
            )
            body = _PeerLinkProbeBody.model_validate(params)
        except ValueError, ValidationError, TypeError:
            return _json_error(
                "InvalidPeerPair", "Invalid Executor pair", status_code=400
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )
        try:
            if request.method == "POST":
                result = await runtime.peer_links.probe(
                    body.source_executor_id,
                    body.destination_executor_id,
                )
                audit(
                    "executor_peer_link_probed",
                    source_executor_id=body.source_executor_id,
                    destination_executor_id=body.destination_executor_id,
                    status=result["status"],
                    reason=result["reason"],
                )
            else:
                result = await runtime.peer_links.read(
                    body.source_executor_id,
                    body.destination_executor_id,
                )
            return _json_ok(result)
        except LookupError:
            return _json_error(
                "UnknownExecutor", "Executor not found", status_code=404
            )
        except LinkProbeBusy as exc:
            return _json_error("LinkProbeBusy", str(exc), status_code=429)
        except ValueError:
            return _json_error(
                "InvalidPeerPair", "Invalid Executor pair", status_code=400
            )

    async def diagnostics(request: Request) -> Response:
        """Authorized, on-demand Executor diagnostics; never serve raw config."""
        _require_executor_admin_scope()
        executor_id = (request.query_params.get("executor_id") or "").strip()
        if not executor_id or len(executor_id.encode("utf-8")) > 128:
            return _json_error(
                "InvalidExecutorId", "Invalid executor_id", status_code=400
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control is unavailable", status_code=503
            )
        record = runtime.control_state.snapshot_executors().get(executor_id)
        if record is None or record.revoked_at is not None:
            return _json_error(
                "ExecutorNotFound", "Executor does not exist", status_code=404
            )
        control = await asyncio.to_thread(
            manifest_diagnostics,
            runtime.config.agent_config_dir,
            owner="control",
        )
        control["enabled"] = runtime.config.agent_bridge_enabled
        online = await runtime.executor_transport.is_online(executor_id)
        if not online:
            return _json_ok(
                {
                    "executor_id": executor_id,
                    "status": "offline",
                    "control_mcp": control,
                    "executor": None,
                }
            )
        try:
            result = await runtime.executor_transport.call(
                executor_id, "ui.executor_diagnostics", {}, timeout_s=8
            )
            if not result.ok or not isinstance(result.result, dict):
                raise RuntimeError("diagnostic RPC unavailable")
            payload = cast(dict[str, Any], result.result)

            # Allowlist data from a peer: a faulty or mismatched Executor must
            # never reflect raw secrets, env, manifest or file paths to UI.
            def rows(
                values: Any, *, fields: tuple[str, ...]
            ) -> list[dict[str, Any]]:
                if not isinstance(values, list):
                    return []
                selected = []
                for value in values[:32]:
                    if not isinstance(value, dict):
                        continue
                    row = {}
                    for key in fields:
                        field = value.get(key)
                        if key == "enabled":
                            if type(field) is bool:
                                row[key] = field
                        elif key == "type":
                            if isinstance(field, str) and field in {
                                "http",
                                "stdio",
                            }:
                                row[key] = field
                        elif key == "source":
                            if isinstance(field, str) and field in {
                                "managed",
                                "global",
                                "project",
                                "control",
                            }:
                                row[key] = field
                        elif isinstance(field, str):
                            row[key] = field[:80]
                    selected.append(row)
                return selected

            raw_bridge = payload.get("bridge")
            raw_skills = payload.get("skills")
            bridge: dict[str, Any] = (
                cast(dict[str, Any], raw_bridge)
                if isinstance(raw_bridge, dict)
                else {}
            )
            skill: dict[str, Any] = (
                cast(dict[str, Any], raw_skills)
                if isinstance(raw_skills, dict)
                else {}
            )
            snapshot = {
                "bridge": {
                    "status": bridge.get("status")
                    if isinstance(bridge.get("status"), str)
                    and bridge["status"]
                    in {
                        "loaded",
                        "missing_config",
                        "invalid_config",
                        "unavailable",
                    }
                    else "unavailable",
                    "errors": min(100, bridge.get("errors", 0))
                    if type(bridge.get("errors")) is int
                    and bridge["errors"] >= 0
                    else 0,
                    "servers": rows(
                        bridge.get("servers"),
                        fields=("name", "type", "enabled"),
                    ),
                    "truncated": bridge.get("truncated") is True,
                },
                "skills": {
                    "enabled": skill.get("enabled") is True,
                    "unavailable": skill.get("unavailable") is True,
                    "selected": rows(
                        skill.get("selected"), fields=("name", "source")
                    ),
                    "overridden": rows(
                        skill.get("overridden"), fields=("name", "source")
                    ),
                    "warnings": min(100, skill.get("warnings", 0))
                    if type(skill.get("warnings")) is int
                    and skill["warnings"] >= 0
                    else 0,
                    "duplicates": min(100, skill.get("duplicates", 0))
                    if type(skill.get("duplicates")) is int
                    and skill["duplicates"] >= 0
                    else 0,
                },
            }
            return _json_ok(
                {
                    "executor_id": executor_id,
                    "status": "available",
                    "control_mcp": control,
                    "executor": snapshot,
                }
            )
        except ConnectionError, RuntimeError, TimeoutError, ValueError:
            return _json_ok(
                {
                    "executor_id": executor_id,
                    "status": "unavailable",
                    "control_mcp": control,
                    "executor": None,
                }
            )

    async def integration_auth(request: Request) -> Response:
        """Credential metadata and mutations on the owning Control or Executor."""
        try:
            require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if request.method == "GET":
            owner = request.query_params.get("owner")
            name = request.query_params.get("name")
            executor_id = request.query_params.get("executor_id")
            action = "status"
            secret_name = secret_value = None
        else:
            try:
                body = _IntegrationAuthBody.model_validate(await request.json())
            except ValidationError, ValueError, TypeError:
                return _json_error(
                    "InvalidAuthRequest",
                    "Invalid MCP auth fields",
                    status_code=400,
                )
            owner, name, executor_id = body.owner, body.name, body.executor_id
            action, secret_name, secret_value = (
                body.action,
                body.secret_name,
                body.secret_value,
            )
        if owner not in {"control", "executor"} or not name or len(name) > 128:
            return _json_error(
                "InvalidAuthRequest",
                "Select a configured MCP server",
                status_code=400,
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )
        if owner == "executor":
            if not executor_id or len(executor_id) > 128:
                return _json_error(
                    "InvalidExecutor", "Select an Executor", status_code=400
                )
            record = runtime.control_state.snapshot_executors().get(executor_id)
            if record is None or record.revoked_at is not None:
                return _json_error(
                    "UnknownExecutor", "Unknown Executor", status_code=404
                )
            if not await runtime.executor_transport.is_online(executor_id):
                return _json_error(
                    "OfflineExecutor", "Executor offline", status_code=503
                )
        try:
            server = None
            if owner == "control" and action in {"logout", "clear_oauth"}:
                configured = load_agent_manifest(
                    runtime.config.agent_config_dir, read_only=True
                )
                server = configured.data.mcp_servers.get(name)
                if (
                    not server
                    or server.type != "http"
                    or server.auth.mode != "oauth"
                ):
                    raise ValueError("Select a configured Control OAuth MCP")
                broker = getattr(request.app.state, "browser_mcp_oauth", None)
                if broker is not None:
                    broker.cancel_credential(credential_store_key(name, server))
            if owner == "control" and action == "logout":
                assert server is not None
                store = AgentAuthStore(runtime.config.agent_auth_dir)
                revocation = await revoke_stored_oauth(store, name, server)
                changed = store.clear_oauth(credential_store_key(name, server))
                result = {
                    "changed": changed,
                    "auth": oauth_status(store, name, server),
                    "remote_revocation": revocation.status,
                }
            elif owner == "control":
                result = await asyncio.to_thread(
                    manage_mcp_auth,
                    runtime.config.agent_config_dir,
                    runtime.config.agent_auth_dir,
                    action,
                    name=name,
                    owner_type="network",
                    secret_name=secret_name,
                    secret_value=secret_value,
                )
            else:
                args = {"action": action, "name": name}
                if secret_name is not None:
                    args["secret_name"] = secret_name
                if secret_value is not None:
                    args["secret_value"] = secret_value
                try:
                    response = await runtime.executor_transport.call(
                        executor_id,
                        "ui.mcp.auth",
                        args,
                        timeout_s=12,
                    )
                except asyncio.CancelledError as exc:
                    if action != "status" and _remote_write_may_have_run(exc):
                        runtime.agent_bridge.invalidate_all_discovery()
                    raise
                except (RuntimeError, OSError) as exc:
                    if action != "status" and _remote_write_may_have_run(exc):
                        runtime.agent_bridge.invalidate_all_discovery()
                    return _json_error(
                        "AuthUnavailable",
                        "MCP auth service unavailable",
                        status_code=503,
                    )
                if not response.ok:
                    raise ValueError("Executor rejected MCP auth request")
                if not isinstance(response.result, dict):
                    if action != "status":
                        runtime.agent_bridge.invalidate_all_discovery()
                    return _json_error(
                        "AuthUnavailable",
                        "MCP auth service unavailable",
                        status_code=503,
                    )
                result = response.result
            if request.method == "POST" and result.get("changed") is True:
                runtime.agent_bridge.invalidate_all_discovery()
            if request.method == "POST":
                audit(
                    "integration_auth_management",
                    owner=owner,
                    executor_id=executor_id,
                    action=action,
                    name=name,
                    ok=True,
                )
            return _json_ok(result)
        except RuntimeError, TimeoutError, ConnectionError:
            if request.method == "POST" and owner == "executor":
                runtime.agent_bridge.invalidate_all_discovery()
            return _json_error(
                "AuthUnavailable",
                "MCP auth service unavailable",
                status_code=503,
            )
        except ValidationError, KeyError, ValueError, OSError:
            return _json_error(
                "AuthRejected",
                "Invalid MCP auth operation; check server and references",
                status_code=409,
            )

    async def integration_test(request: Request) -> Response:
        """Explicitly test only one configured MCP; no background probing."""
        try:
            require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            body = _IntegrationTestBody.model_validate(await request.json())
        except ValidationError, ValueError, TypeError:
            return _json_error(
                "InvalidTestRequest", "Invalid MCP selection", status_code=400
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )
        if body.owner == "executor":
            record = runtime.control_state.snapshot_executors().get(
                body.executor_id or ""
            )
            if record is None or record.revoked_at is not None:
                return _json_error(
                    "UnknownExecutor", "Unknown Executor", status_code=404
                )
            if not await runtime.executor_transport.is_online(
                record.executor_id
            ):
                return _json_error(
                    "OfflineExecutor", "Executor offline", status_code=503
                )
        try:
            if body.owner == "control":
                result = await asyncio.to_thread(
                    test_mcp_connection,
                    runtime.config.agent_config_dir,
                    runtime.config.agent_auth_dir,
                    body.name,
                    owner_type="network",
                    probe_timeout_s=runtime.config.agent_mcp_probe_timeout_s,
                    call_timeout_s=runtime.config.agent_mcp_call_timeout_s,
                )
            else:
                response = await runtime.executor_transport.call(
                    body.executor_id,
                    "ui.mcp.test",
                    {"name": body.name, "action": "test"},
                    timeout_s=max(
                        12, runtime.config.agent_mcp_probe_timeout_s + 3
                    ),
                )
                if not response.ok or not isinstance(response.result, dict):
                    raise ValueError("Executor MCP probe unavailable")
                result = response.result
            audit(
                "integration_test",
                owner=body.owner,
                executor_id=body.executor_id,
                name=body.name,
                status=result.get("status"),
            )
            return _json_ok(result)
        except ValidationError, KeyError, ValueError, OSError:
            return _json_error(
                "TestRejected",
                "MCP test rejected or unavailable",
                status_code=409,
            )
        except RuntimeError, TimeoutError, ConnectionError:
            return _json_error(
                "TestUnavailable",
                "MCP test service unavailable",
                status_code=503,
            )

    async def integration_move(request: Request) -> Response:
        """Apply edited MCP configuration and a new owner, then retire the source.

        Different hosts do not share a filesystem or transaction coordinator.
        A new entry is registered disabled; on a definite source conflict the
        destination is rolled back. Uncertain outcomes are reported for recovery
        rather than blindly deleting the only remaining copy.
        """
        try:
            require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            body = _IntegrationMoveBody.model_validate(await request.json())
        except ValidationError, ValueError, TypeError:
            return _json_error(
                "InvalidMove", "Invalid MCP movement fields", status_code=400
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )

        attempted_write = False

        async def op(
            owner: str,
            executor_id: str | None,
            action: str,
            *,
            config: ManagedMcpConfig | None = None,
            revision: str | None = None,
        ) -> dict[str, Any]:
            nonlocal attempted_write
            if owner == "executor":
                record = runtime.control_state.snapshot_executors().get(
                    executor_id or ""
                )
                if record is None or record.revoked_at is not None:
                    raise ValueError("Unknown target or source Executor")
                if not await runtime.executor_transport.is_online(
                    record.executor_id
                ):
                    raise ConnectionError("Executor offline")
                args: dict[str, Any] = {"action": action, "name": body.name}
                if config is not None:
                    args["config"] = config.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    )
                if revision is not None:
                    args["expected_revision"] = revision
                if action != "get":
                    attempted_write = True
                response = await runtime.executor_transport.call(
                    record.executor_id,
                    "ui.mcp.manage",
                    args,
                    timeout_s=12,
                )
                if not response.ok or not isinstance(response.result, dict):
                    raise ValueError(f"Executor rejected MCP {action}")
                result = response.result
            else:
                if action != "get":
                    attempted_write = True
                result = await asyncio.to_thread(
                    manage_mcp_manifest,
                    runtime.config.agent_config_dir,
                    action,
                    name=body.name,
                    config=config,
                    owner_type="network",
                    auth_dir=runtime.config.agent_auth_dir,
                    expected_revision=revision,
                )
            if action != "get":
                runtime.agent_bridge.invalidate_all_discovery()
            return result

        source = (
            body.owner,
            body.executor_id if body.owner == "executor" else None,
        )
        target = (
            body.destination_owner,
            body.destination_executor_id
            if body.destination_owner == "executor"
            else None,
        )
        if source == target:
            return _json_error(
                "SameLocation", "Use the ordinary Save action", status_code=400
            )
        if body.config.type != ("http" if target[0] == "control" else "stdio"):
            return _json_error(
                "InvalidTransport",
                "MCP connection type must match the new location",
                status_code=400,
            )
        # A server's secret references are local to its source owner. Do not
        # silently ship secrets/tokens through Control, or install dead refs.
        if (
            body.config.auth.mode == "secret"
            or body.config.env
            or body.config.headers
        ):
            return _json_error(
                "CredentialMoveUnsupported",
                "Remove private credential references before moving; configure them on the destination after Apply",
                status_code=409,
            )
        # Fresh target identity prevents accidental reuse of owner-private OAuth
        # tokens or credentials when the original source is left behind.
        config_data = body.config.model_dump(mode="json", by_alias=True)
        config_data["integrationId"] = "ui-" + uuid.uuid4().hex
        enabled = bool(body.config.enabled)
        config_data["enabled"] = False
        staged = ManagedMcpConfig.model_validate(config_data)

        staged_revision: str | None = None

        async def rollback() -> bool:
            if staged_revision is None:
                return False
            try:
                # Only delete our own untouched staged entry. Another admin may
                # have edited or replaced the target while the move was running.
                await op(*target, "remove", revision=staged_revision)
                return True
            except (
                ValueError,
                KeyError,
                RuntimeError,
                TimeoutError,
                OSError,
                ConnectionError,
            ):
                return False

        try:
            before = await op(*source, "get")
            if before["server"]["revision"] != body.expected_revision:
                return _json_error(
                    "SourceChanged",
                    "Source MCP changed; reload before Apply",
                    status_code=409,
                )
            await op(*target, "register", config=staged)
            staged_row = (await op(*target, "get"))["server"]
            if staged_row["integrationId"] != staged.integration_id:
                raise ConnectionError("Staged MCP identity changed")
            staged_revision = staged_row["revision"]
        except ValueError, KeyError, ValidationError:
            return _json_error(
                "MoveRejected",
                "Source changed or target name already exists",
                status_code=409,
            )
        except TimeoutError, OSError, RuntimeError, ConnectionError:
            # Reading an unavailable source changes nothing; a timed-out write
            # may have committed remotely despite the missing acknowledgement.
            if attempted_write:
                runtime.agent_bridge.invalidate_all_discovery()
            return _json_error(
                "MoveUnavailable",
                "Source or destination unavailable; reload both locations",
                status_code=503,
            )

        try:
            await op(*source, "remove", revision=body.expected_revision)
        except ValueError, KeyError:
            recovered = await rollback()
            return _json_error(
                "SourceChanged",
                "Source changed; target rolled back"
                if recovered
                else "Source changed; target may require manual cleanup",
                status_code=409 if recovered else 503,
            )
        except TimeoutError, OSError, RuntimeError, ConnectionError:
            # A remote removal might have committed before losing its reply.
            # Deleting the destination here could lose the MCP permanently.
            runtime.agent_bridge.invalidate_all_discovery()
            audit(
                "integration_move_uncertain",
                name=body.name,
                source=source[0],
                destination=target[0],
            )
            return _json_error(
                "MoveUncertain",
                "Source removal unconfirmed; inspect both locations before retry",
                status_code=503,
            )

        if enabled:
            try:
                staged_row = await op(*target, "get")
                await op(
                    *target, "enable", revision=staged_row["server"]["revision"]
                )
            except (
                ValueError,
                KeyError,
                RuntimeError,
                TimeoutError,
                OSError,
                ConnectionError,
            ):
                runtime.agent_bridge.invalidate_all_discovery()
                audit(
                    "integration_move_partial",
                    name=body.name,
                    source=source[0],
                    destination=target[0],
                )
                return _json_error(
                    "MoveNeedsEnable",
                    "MCP moved but remains disabled; enable it at the destination",
                    status_code=503,
                )
        audit(
            "integration_move",
            name=body.name,
            source=source[0],
            destination=target[0],
            source_executor_id=source[1],
            destination_executor_id=target[1],
        )
        return _json_ok(
            {
                "name": body.name,
                "moved": True,
                "reauthorization_required": body.config.auth.mode != "none",
            }
        )

    async def skill_move(request: Request) -> Response:
        """Transfer a single-file Skill via disabled staging and CAS removal."""
        try:
            require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            body = _SkillMoveBody.model_validate(await request.json())
        except ValidationError, ValueError, TypeError:
            return _json_error(
                "InvalidMove", "Invalid Skill movement request", status_code=400
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )
        source = (
            body.owner,
            body.executor_id if body.owner == "executor" else None,
        )
        target = (
            body.destination_owner,
            body.destination_executor_id
            if body.destination_owner == "executor"
            else None,
        )
        if source == target:
            return _json_error(
                "SameLocation", "Use ordinary Apply", status_code=400
            )

        async def op(
            location, action, *, content=None, revision=None, entry_only=False
        ):
            owner, executor_id = location
            if owner == "control":
                return await asyncio.to_thread(
                    manage_skill,
                    runtime.config.agent_config_dir,
                    action,
                    name=body.name,
                    content=content,
                    expected_revision=revision,
                    entry_only=entry_only,
                )
            record = runtime.control_state.snapshot_executors().get(
                executor_id or ""
            )
            if record is None or record.revoked_at is not None:
                raise ValueError("Unknown source or destination Executor")
            if not await runtime.executor_transport.is_online(
                record.executor_id
            ):
                raise ConnectionError("Executor offline")
            args = {"action": action, "name": body.name}
            if content is not None:
                args["content"] = content
            if revision is not None:
                args["expected_revision"] = revision
            if entry_only:
                args["entry_only"] = True
            response = await runtime.executor_transport.call(
                record.executor_id,
                "ui.skill.manage",
                args,
                timeout_s=12,
            )
            if not response.ok or not isinstance(response.result, dict):
                raise ValueError(f"Executor rejected Skill {action}")
            return response.result

        staged_revision = None

        async def rollback():
            if staged_revision is None:
                return False
            try:
                await op(
                    target, "delete", revision=staged_revision, entry_only=True
                )
                return True
            except (
                ValueError,
                KeyError,
                RuntimeError,
                TimeoutError,
                OSError,
                ConnectionError,
            ):
                return False

        try:
            before = (await op(source, "get"))["skill"]
            if before["revision"] != body.expected_revision:
                return _json_error(
                    "SourceChanged",
                    "Skill changed; reload before Apply",
                    status_code=409,
                )
            if before.get("has_assets"):
                return _json_error(
                    "BundleMoveUnsupported",
                    "Skill contains auxiliary files; cannot move only SKILL.md",
                    status_code=409,
                )
            staged = (await op(target, "stage", content=body.content))["skill"]
            staged_revision = staged["revision"]
            enabled = before["enabled"] is True
        except ValueError, KeyError, ValidationError:
            return _json_error(
                "MoveRejected",
                "Source changed or target Skill already exists",
                status_code=409,
            )
        except TimeoutError, OSError, RuntimeError, ConnectionError:
            return _json_error(
                "MoveUnavailable",
                "Inspect both locations before retrying",
                status_code=503,
            )

        try:
            await op(
                source,
                "delete",
                revision=body.expected_revision,
                entry_only=True,
            )
        except ValueError, KeyError:
            recovered = await rollback()
            return _json_error(
                "SourceChanged",
                "Source changed or gained auxiliary files; target rolled back"
                if recovered
                else "Source changed; inspect staged target before retrying",
                status_code=409 if recovered else 503,
            )
        except TimeoutError, OSError, RuntimeError, ConnectionError:
            audit(
                "skill_move_uncertain",
                name=body.name,
                source=source[0],
                destination=target[0],
            )
            return _json_error(
                "MoveUncertain",
                "Source removal unconfirmed; inspect both locations",
                status_code=503,
            )

        if enabled:
            try:
                activated = await op(target, "enable", revision=staged_revision)
                if activated["skill"]["enabled"] is not True:
                    raise ValueError("Destination Skills globally disabled")
            except (
                ValueError,
                KeyError,
                RuntimeError,
                TimeoutError,
                OSError,
                ConnectionError,
            ):
                audit(
                    "skill_move_partial",
                    name=body.name,
                    source=source[0],
                    destination=target[0],
                )
                return _json_error(
                    "MoveNeedsEnable",
                    "Skill moved but remains disabled; check destination Skill settings",
                    status_code=503,
                )
        audit(
            "skill_move",
            name=body.name,
            source=source[0],
            destination=target[0],
            source_executor_id=source[1],
            destination_executor_id=target[1],
        )
        return _json_ok({"name": body.name, "moved": True})

    async def skill_files(request: Request) -> Response:
        """Edit text files under one Executor-owned managed Skill bundle."""
        try:
            require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
        except MissingOAuthScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            data = (
                dict(request.query_params)
                if request.method == "GET"
                else await request.json()
            )
            body = _SkillFileBody.model_validate(data)
        except ValidationError, ValueError, TypeError:
            return _json_error(
                "InvalidSkillFileRequest",
                "Invalid Skill file fields",
                status_code=400,
            )
        if (request.method == "GET") != (body.action in {"list", "get"}):
            return _json_error(
                "InvalidSkillFileMethod",
                "Use GET for reads and POST for changes",
                status_code=405,
            )
        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control unavailable", status_code=503
            )
        executor = runtime.control_state.snapshot_executors().get(
            body.executor_id
        )
        if executor is None or executor.revoked_at is not None:
            return _json_error(
                "UnknownExecutor", "Unknown Executor", status_code=404
            )
        if not await runtime.executor_transport.is_online(body.executor_id):
            return _json_error(
                "OfflineExecutor", "Executor offline", status_code=503
            )
        try:
            response = await runtime.executor_transport.call(
                body.executor_id,
                "ui.skill.files",
                body.model_dump(exclude_none=True),
                timeout_s=12,
            )
        except RuntimeError, OSError:
            return _json_error(
                "SkillFilesUnavailable",
                "Executor file service unavailable; refresh before retrying",
                status_code=503,
            )
        if not response.ok:
            return _json_error(
                "SkillFileRejected",
                "Skill file operation rejected; reload before editing",
                status_code=409,
            )
        if not isinstance(response.result, dict):
            return _json_error(
                "SkillFilesUnavailable",
                "Executor file response unavailable",
                status_code=503,
            )
        if request.method == "POST":
            audit(
                "skill_file_management",
                executor_id=body.executor_id,
                name=body.name,
                action=body.action,
                path=body.path,
                ok=True,
            )
        return _json_ok(response.result)

    async def integrations(request: Request) -> Response:
        """Owner-scoped MCP/Skill CRUD for the Executor management workspace."""
        _require_executor_admin_scope()
        if request.method == "GET":
            owner = request.query_params.get("owner", "executor")
            kind = request.query_params.get("kind", "")
            action = request.query_params.get("action", "list")
            name = request.query_params.get("name")
            executor_id = request.query_params.get("executor_id")
            config = None
            content = None
            revision = None
        else:
            try:
                body = _IntegrationMutationBody.model_validate(
                    await request.json()
                )
            except ValidationError, ValueError, TypeError:
                return _json_error(
                    "InvalidIntegrationRequest",
                    "Invalid management fields",
                    status_code=400,
                )
            owner, kind, action, name = (
                body.owner,
                body.kind,
                body.action,
                body.name,
            )
            executor_id, config = body.executor_id, body.config
            content, revision = body.content, body.expected_revision
            # The WebUI operator should not need to invent a credential-store
            # identity. Assign an opaque stable one before the owner validates
            # or persists a newly registered authenticated MCP server.
            if (
                kind == "mcp"
                and action == "register"
                and isinstance(config, dict)
                and config.get("integrationId") is None
                and isinstance(config.get("auth"), dict)
                and config["auth"].get("mode") in {"secret", "oauth"}
            ):
                config = {**config, "integrationId": "ui-" + uuid.uuid4().hex}
        if owner not in {"control", "executor"} or kind not in {"mcp", "skill"}:
            return _json_error(
                "InvalidOwner",
                "Unknown integration owner or kind",
                status_code=400,
            )
        if not isinstance(action, str) or action not in (
            {"list", "get", "register", "update", "enable", "disable", "remove"}
            if kind == "mcp"
            else {
                "list",
                "get",
                "create",
                "update",
                "enable",
                "disable",
                "delete",
                "validate",
            }
        ):
            return _json_error(
                "InvalidAction",
                "Unsupported management action",
                status_code=400,
            )
        if action != "list" and (not name or len(name) > 128):
            return _json_error(
                "InvalidName", "A bounded name is required", status_code=400
            )
        if action != "list":
            # Reading a complete editable Skill or MCP config also requires
            # management authorization, not just Executor listing permission.
            try:
                require_oauth_scopes((SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE))
            except MissingOAuthScopeError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        if (
            request.method == "POST"
            and action in {"update", "enable", "disable", "delete", "remove"}
            and not revision
        ):
            return _json_error(
                "RevisionRequired",
                "Reload the entry before modifying it",
                status_code=400,
            )
        if request.method == "GET" and action not in {"list", "get"}:
            return _json_error(
                "InvalidMethod", "Mutations require POST", status_code=405
            )
        if request.method == "POST" and action in {"list", "get"}:
            return _json_error(
                "InvalidMethod", "Use GET to read integrations", status_code=405
            )

        runtime = getattr(request.app.state, "control_runtime", None)
        if runtime is None:
            return _json_error(
                "Unavailable", "Control is unavailable", status_code=503
            )
        if owner == "executor":
            if not executor_id or len(executor_id) > 128:
                return _json_error(
                    "InvalidExecutor", "Select an Executor", status_code=400
                )
            record = runtime.control_state.snapshot_executors().get(executor_id)
            if record is None or record.revoked_at is not None:
                return _json_error(
                    "UnknownExecutor", "Unknown Executor", status_code=404
                )
            if not await runtime.executor_transport.is_online(executor_id):
                return _json_error(
                    "OfflineExecutor", "Executor is offline", status_code=503
                )

        try:
            if owner == "control":
                if kind == "skill":
                    result = await asyncio.to_thread(
                        manage_skill,
                        runtime.config.agent_config_dir,
                        action,
                        name=name,
                        content=content,
                        expected_revision=revision,
                    )
                else:
                    mcp_config = (
                        ManagedMcpConfig.model_validate(config)
                        if config is not None
                        else None
                    )
                    result = await asyncio.to_thread(
                        manage_mcp_manifest,
                        runtime.config.agent_config_dir,
                        action,
                        name=name,
                        config=mcp_config,
                        owner_type="network",
                        auth_dir=runtime.config.agent_auth_dir,
                        expected_revision=revision,
                    )
                    if action == "get" and isinstance(name, str):
                        manifest = load_agent_manifest(
                            runtime.config.agent_config_dir
                        )
                        current = manifest.data.mcp_servers[name]
                        try:
                            result["editable_config"] = (
                                ManagedMcpConfig.model_validate(
                                    current.model_dump(
                                        mode="json", by_alias=True
                                    )
                                ).model_dump(
                                    mode="json",
                                    by_alias=True,
                                    exclude_none=True,
                                )
                            )
                        except ValidationError:
                            result["requires_replacement"] = True
            else:
                args: dict[str, Any] = {"action": action}
                if name is not None:
                    args["name"] = name
                if kind == "skill":
                    if content is not None:
                        args["content"] = content
                    if revision is not None:
                        args["expected_revision"] = revision
                else:
                    if config is not None:
                        args["config"] = config
                    if revision is not None:
                        args["expected_revision"] = revision
                try:
                    response = await runtime.executor_transport.call(
                        executor_id,
                        "ui.skill.manage"
                        if kind == "skill"
                        else "ui.mcp.manage",
                        args,
                        timeout_s=12,
                    )
                except asyncio.CancelledError as exc:
                    if (
                        kind == "mcp"
                        and action not in {"list", "get"}
                        and _remote_write_may_have_run(exc)
                    ):
                        runtime.agent_bridge.invalidate_all_discovery()
                    raise
                except (RuntimeError, OSError) as exc:
                    if (
                        kind == "mcp"
                        and action not in {"list", "get"}
                        and _remote_write_may_have_run(exc)
                    ):
                        runtime.agent_bridge.invalidate_all_discovery()
                    return _json_error(
                        "ManagementUnavailable",
                        "Executor management unavailable",
                        status_code=503,
                    )
                if not response.ok:
                    raise ValueError(
                        "Executor rejected the integration operation"
                    )
                if not isinstance(response.result, dict):
                    if kind == "mcp" and action not in {"list", "get"}:
                        runtime.agent_bridge.invalidate_all_discovery()
                    return _json_error(
                        "ManagementUnavailable",
                        "Executor management unavailable",
                        status_code=503,
                    )
                result = response.result
            if action == "list" and isinstance(result, dict):
                try:
                    require_oauth_scopes(
                        (SCOPE_EXECUTOR_USE, SCOPE_SHELL_WRITE)
                    )
                    result = {**result, "can_manage": True}
                except MissingOAuthScopeError:
                    result = {**result, "can_manage": False}
            if request.method == "POST" and kind == "mcp":
                runtime.agent_bridge.invalidate_all_discovery()
            if request.method == "POST":
                audit(
                    "integration_management",
                    owner=owner,
                    executor_id=executor_id,
                    kind=kind,
                    action=action,
                    name=name,
                    ok=True,
                )
            return _json_ok(result)
        except RuntimeError, TimeoutError, ConnectionError:
            if (
                request.method == "POST"
                and owner == "executor"
                and kind == "mcp"
            ):
                runtime.agent_bridge.invalidate_all_discovery()
            return _json_error(
                "ManagementUnavailable",
                "Executor management unavailable",
                status_code=503,
            )
        except ValidationError, KeyError, ValueError, OSError:
            return _json_error(
                "ManagementRejected",
                "Invalid or conflicting integration change; reload and check the fields",
                status_code=409,
            )

    async def executor_action(request: Request) -> Response:
        _require_executor_admin_scope()
        action = str(request.path_params.get("action") or "")
        try:
            raw = await request.json()
            if action == "rename":
                body = _RenameExecutorBody.model_validate(raw)
                result = await fleet.execute(
                    action="rename",
                    executor_id=body.executor_id,
                    name=body.name,
                )
                return _json_ok(
                    None
                    if result.executor is None
                    else result.executor.model_dump(mode="json"),
                    "Executor renamed",
                )
            if action in {"reset", "drain", "resume", "revoke"}:
                body = _RevokeExecutorBody.model_validate(raw)
                result = await fleet.execute(
                    action=action,
                    executor_id=body.executor_id,
                )
                data = (
                    {}
                    if result.executor is None
                    else result.executor.model_dump(mode="json")
                )
                if result.cancelled_queued is not None:
                    data["cancelled_queued"] = result.cancelled_queued
                if result.preserved_offered is not None:
                    data["preserved_offered"] = result.preserved_offered
                return _json_ok(data, f"Executor {action} complete")
            return _json_error(
                "UnsupportedExecutorAction",
                f"Unsupported executor action: {action}",
                status_code=400,
            )
        except KeyError, ExecutorNotFoundError:
            return _json_error(
                "ExecutorNotFound", "Executor does not exist", status_code=404
            )
        except ValidationError as exc:
            return _json_error(
                "InvalidExecutorMutation", str(exc), status_code=400
            )
        except ValueError as exc:
            return _json_error(
                "InvalidExecutorMutation", str(exc), status_code=400
            )

    return [
        Route(api_prefix + "/pair", pair, methods=["GET", "POST"]),
        Route(api_prefix + "/executors", executors, methods=["GET"]),
        Route(
            api_prefix + "/integrations", integrations, methods=["GET", "POST"]
        ),
        Route(
            api_prefix + "/integrations/skill-files",
            skill_files,
            methods=["GET", "POST"],
        ),
        Route(
            api_prefix + "/integrations/move",
            integration_move,
            methods=["POST"],
        ),
        Route(
            api_prefix + "/integrations/skill-move",
            skill_move,
            methods=["POST"],
        ),
        Route(
            api_prefix + "/integrations/auth",
            integration_auth,
            methods=["GET", "POST"],
        ),
        Route(
            api_prefix + "/integrations/test",
            integration_test,
            methods=["POST"],
        ),
        Route(
            api_prefix + "/executors/diagnostics", diagnostics, methods=["GET"]
        ),
        Route(
            api_prefix + "/executors/peer-link",
            peer_link,
            methods=["GET", "POST"],
        ),
        Route(
            api_prefix + "/executors/{action}",
            executor_action,
            methods=["POST"],
        ),
    ]
