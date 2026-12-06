"""Opt-in WorkGate-native Hosted Chat generation transport."""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from workgate_chat.hosted_chat.actions.action_effects import ACTION_CAPABILITY
from workgate_chat.hosted_chat.approvals.approval_claims import (
    ApprovalClaimStore,
)
from workgate_chat.hosted_chat.attachments.attachment_history import (
    replay_tool_attachment,
)
from workgate_chat.hosted_chat.attachments.attachment_recovery import (
    recover_private_attachments,
)
from workgate_chat.hosted_chat.content_filters import ContentFilterBlocked
from workgate_chat.hosted_chat.generations.generation_protocol import (
    request_protocol,
)
from workgate_chat.hosted_chat.generations.generation_supervisor import (
    GenerationCapacityExceeded,
)
from workgate_chat.hosted_chat.generations.generations import (
    Generation,
    GenerationConflict,
    GenerationStore,
)
from workgate_chat.hosted_chat.graph.steering import (
    SteeringStore,
    SteerRejection,
)
from workgate_chat.hosted_chat.memory.memory_tools import MEMORY_TOOLS
from workgate_chat.hosted_chat.skills.managed_skill_runtime import SKILL_TOOLS
from workgate_chat.hosted_chat.storage.database import DB_NAME, SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
)
from workgate_chat.hosted_chat.tools.ask_user_tools import (
    ASK_USER_QUESTION_TOOL_NAME,
)
from workgate_chat.hosted_chat.tools.machine_permissions import (
    require_machine_scope,
)
from workgate_chat.hosted_chat.web.web_research import WEB_SEARCH_CAPABILITY
from workgate_control.control.runtime import ControlRuntime
from workgate_control.oauth.core.context import current_oauth_claims
from workgate_control.oauth.core.scopes import (
    SUPPORTED_OAUTH_SCOPE_SET,
    scope_set,
)
from workgate_control.oauth.protocol.token_codec import validate_bearer_token
from workgate_control.ui.http.routes import (
    UI_API_PREFIX,
    revalidate_browser_session,
)

from ..control_host.cancellation import sweep_native_cancellations
from ..control_host.event_host import tick_event_generations
from ..control_host.generation_host import run_authenticated_generation
from ..control_host.installed_skills import installed_result
from ..control_host.native_creation import _registered
from ..control_host.native_dispatch import ROOT_NATIVE_TOOLS
from ..control_host.schedule_host import tick_scheduled_generations
from ..plugin_state import configure_generation_cleanup, generation_supervisor

_PREFIX = UI_API_PREFIX + "/chat/generations"
_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
_TERMINAL = {"complete", "error", "aborted", "interrupted", "requires_action"}


@dataclass(frozen=True)
class _Principal:
    owner: str
    scopes: frozenset[str]
    expires: int | None
    check: Callable[[], None]


def _principal(runtime: ControlRuntime, request: Request) -> _Principal:
    claims = current_oauth_claims()
    if claims is None:
        if runtime.config.auth_mode != "none":
            raise PermissionError(
                "Hosted Chat requires an authenticated principal"
            )
        return _Principal(
            "local-user", SUPPORTED_OAUTH_SCOPE_SET, None, lambda: None
        )
    original = dict(claims)
    owner = original.get("sub")
    expiry = original.get("exp")
    if not isinstance(owner, str) or not owner or type(expiry) is not int:
        raise PermissionError(
            "Hosted Chat requires a finite authenticated grant"
        )
    scopes = frozenset(
        scope_set(str(original.get("scope") or ""))
    ).intersection(SUPPORTED_OAUTH_SCOPE_SET)
    authorization = request.headers.get("authorization")
    if authorization is not None:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise PermissionError("Invalid Hosted Chat credential")

        def read_bearer():
            return validate_bearer_token(token)

        read_claims = read_bearer
    else:

        def read_cookie():
            return revalidate_browser_session(request)

        read_claims = read_cookie

    def check():
        try:
            if expiry <= time.time() or read_claims() != original:
                raise PermissionError("Hosted Chat grant expired or changed")
        except (jwt.PyJWTError, ValueError, OSError) as exc:
            raise PermissionError(
                "Hosted Chat grant is no longer valid"
            ) from exc

    check()
    return _Principal(owner, scopes, expiry, check)


def _body(generation: Generation, *, protocol: int | None = None) -> dict:
    return {
        "runId": generation.run_id,
        "streamId": generation.run_id,
        "conversationId": generation.conversation_id,
        "userMessageId": generation.user_message_id,
        "responseMessageId": generation.response_message_id,
        "generationCreatedAt": generation.generation_created_at,
        "generationProtocolVersion": generation.protocol_version
        if protocol is None
        else protocol,
        "status": generation.status,
        **({"manualCompaction": True} if generation.manual_compaction else {}),
    }


def hosted_chat_generation_routes(runtime: ControlRuntime) -> list[Route]:
    """Use the same protected /api/ui boundary as other native UI routes."""

    next_attachment_recovery = 0.0

    async def cleanup() -> None:
        nonlocal next_attachment_recovery
        # Only existing ledgers require cleanup. An idle, unconfigured host
        # must not initialize storage or acquire any new execution grant.
        if (runtime.config.state_dir / "hosted-chat" / DB_NAME).is_file():
            database = SQLiteDatabase(runtime.config.state_dir)
            try:
                await sweep_native_cancellations(
                    runtime, DurableTaskRepository(database)
                )
                await tick_scheduled_generations(runtime, database)
                await tick_event_generations(runtime, database)
            finally:
                if time.monotonic() >= next_attachment_recovery:
                    # Reuse the shielded, shutdown-drained cleanup worker;
                    # frequent generation wakeups do not rescan attachment journals.
                    next_attachment_recovery = time.monotonic() + 60
                    await asyncio.to_thread(
                        recover_private_attachments, database
                    )

    configure_generation_cleanup(runtime, cleanup)

    def store() -> GenerationStore:
        # No database creation on disabled or unauthenticated requests.
        return GenerationStore(
            SQLiteDatabase(runtime.config.state_dir),
            installed_skill=lambda db, owner, agent, name: installed_result(
                runtime, db, owner, (agent,), name
            ),
        )

    def owned(request: Request, principal: _Principal, repo: GenerationStore):
        run_id = request.path_params["run_id"]
        generation = repo.get(principal.owner, run_id)
        admission = repo.native_admission(principal.owner, run_id)
        if generation is None or admission is None:
            raise KeyError("Generation not found")
        return generation, admission

    def observable(
        request: Request, principal: _Principal, repo: GenerationStore
    ):
        run_id = request.path_params["run_id"]
        generation = repo.get(principal.owner, run_id)
        if generation is None:
            raise KeyError("Generation not found")
        if repo.native_admission(principal.owner, run_id) is not None:
            return generation
        require_machine_scope(
            set(principal.scopes), "read", expires=principal.expires
        )
        with repo.database.read_snapshot() as db:
            row = db.execute(
                "SELECT 1 FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                "WHERE r.id=? AND c.owner=? AND (json_type(r.state,'$.scheduleOccurrenceId')='text' OR json_type(r.state,'$.eventDeliveryId')='text') "
                "AND json_extract(r.state,'$.detachedTaskId') IS NULL "
                "AND json_extract(r.state,'$.completionWakeupTaskId') IS NULL",
                (run_id, principal.owner),
            ).fetchone()
        if row is None:
            raise KeyError("Generation not found")
        return generation

    def require_admission(principal: _Principal, admission: dict) -> set[str]:
        principal.check()
        scopes = set(admission["scopes"])
        if not scopes.issubset(principal.scopes):
            raise PermissionError(
                "Reattachment requires the admitted scope ceiling"
            )
        return scopes

    def launch(
        principal: _Principal,
        repo: GenerationStore,
        generation: Generation,
        admission: dict,
    ) -> bool:
        if generation.status != "running":
            return False
        scopes = require_admission(principal, admission)
        tools = (
            (
                ROOT_NATIVE_TOOLS | MEMORY_TOOLS | {ASK_USER_QUESTION_TOOL_NAME}
                if admission.get("ask_user") is True
                else ROOT_NATIVE_TOOLS | MEMORY_TOOLS
            )
            | {ACTION_CAPABILITY}
            | SKILL_TOOLS
        )
        if type(admission.get("web_search")) is bool:
            tools |= {WEB_SEARCH_CAPABILITY}

        async def authorize_batch(_calls, _state):
            # The native node applies P4 to every effective tool argument
            # and approval edit before execution. This callback owns the
            # current HTTP grant; it must not use persisted scopes as credentials.
            principal.check()

        async def execute():
            return await run_authenticated_generation(
                runtime,
                repo.database,
                principal.owner,
                generation.run_id,
                scopes=scopes,
                expires=principal.expires,
                allowed_tools=tools,
                task_machine=admission["task_machine"],
                check_grant=principal.check,
                authorize_batch=authorize_batch,
            )

        return generation_supervisor(runtime).start(
            principal.owner, generation.run_id, execute
        )

    def failure(error: Exception) -> JSONResponse:
        if isinstance(error, ContentFilterBlocked):
            return JSONResponse(
                error.response(), status_code=400, headers=_HEADERS
            )
        if isinstance(error, GenerationConflict):
            return JSONResponse(
                _body(error.existing), status_code=409, headers=_HEADERS
            )
        if isinstance(error, KeyError):
            return JSONResponse(
                {"error": "Generation or resource not found"},
                status_code=404,
                headers=_HEADERS,
            )
        if isinstance(error, PermissionError):
            return JSONResponse(
                {"error": "Hosted Chat authorization denied"},
                status_code=403,
                headers=_HEADERS,
            )
        return JSONResponse(
            {"error": "Invalid generation request"},
            status_code=400,
            headers=_HEADERS,
        )

    def active_compaction_receipt(
        owner: str, repo: GenerationStore, generation: Generation
    ) -> JSONResponse:
        if generation.manual_compaction:
            return JSONResponse(
                {"runId": generation.run_id, "requestId": "manual"},
                status_code=202,
                headers=_HEADERS,
            )
        try:
            receipt = repo.request_live_compaction(
                owner, generation.conversation_id
            )
        except ValueError as exc:
            return JSONResponse(
                {"error": str(exc)}, status_code=409, headers=_HEADERS
            )
        return JSONResponse(receipt, status_code=202, headers=_HEADERS)

    async def admit_generation(
        request: Request, payload: dict, *, compaction_receipt: bool = False
    ) -> JSONResponse:
        try:
            principal = _principal(runtime, request)
            if not isinstance(payload, dict):
                raise ValueError("Expected object")
            machine = payload.get("taskMachine")
            if machine is not None and (
                not isinstance(machine, str)
                or machine not in _registered(runtime)
            ):
                raise ValueError("Unknown native Executor")
            repo = store()
            try:
                generation, fresh = repo.begin(
                    principal.owner,
                    payload,
                    protocol_version=request_protocol(request, payload),
                    native_admission={
                        "scopes": sorted(principal.scopes),
                        "task_machine": machine,
                    },
                )
            except GenerationConflict as exc:
                if compaction_receipt:
                    return active_compaction_receipt(
                        principal.owner, repo, exc.existing
                    )
                raise
            admission = repo.native_admission(
                principal.owner, generation.run_id
            )
            if admission is None or admission["task_machine"] != machine:
                raise PermissionError("Generation native admission differs")
            try:
                launch(principal, repo, generation, admission)
            except GenerationCapacityExceeded:
                return JSONResponse(
                    {
                        **_body(generation),
                        "error": "Generation host capacity reached",
                    },
                    status_code=429,
                    headers=_HEADERS,
                )
            if compaction_receipt:
                return JSONResponse(
                    {"runId": generation.run_id, "requestId": "manual"},
                    status_code=202,
                    headers=_HEADERS,
                )
            protocol = request_protocol(
                request, payload, stored_version=generation.protocol_version
            )
            return JSONResponse(
                {**_body(generation, protocol=protocol), "resumed": not fresh},
                status_code=202,
                headers=_HEADERS,
            )
        except (
            KeyError,
            ValueError,
            TypeError,
            PermissionError,
            GenerationConflict,
        ) as error:
            return failure(error)

    async def start(request: Request):
        try:
            payload = await request.json()
        except ValueError as error:
            return failure(error)
        return await admit_generation(request, payload)

    async def attach(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation, admission = owned(request, principal, repo)
            try:
                launch(principal, repo, generation, admission)
            except GenerationCapacityExceeded:
                return JSONResponse(
                    {
                        **_body(generation),
                        "error": "Generation host capacity reached",
                    },
                    status_code=429,
                    headers=_HEADERS,
                )
            return JSONResponse(
                _body(generation), status_code=202, headers=_HEADERS
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def discover(request: Request):
        try:
            principal = _principal(runtime, request)
            principal.check()
            require_machine_scope(
                set(principal.scopes), "read", expires=principal.expires
            )
            repo = store()
            conversation_id = request.path_params.get("conversation_id")
            if conversation_id is None:
                result = {
                    "activeJobIds": repo.active_observable_conversations(
                        principal.owner
                    )
                }
            else:
                generation = repo.latest_observable(
                    principal.owner, conversation_id
                )
                result = {
                    "generation": _body(generation)
                    if generation is not None
                    else None
                }
            principal.check()
            return JSONResponse(result, headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def steering_recovery(request: Request):
        try:
            principal = _principal(runtime, request)
            principal.check()
            scopes = set(principal.scopes)
            require_machine_scope(scopes, "read", expires=principal.expires)
            repo = store()
            conversation_id = request.path_params["conversation_id"]
            repo.latest_observable(principal.owner, conversation_id)
            receipts = SteeringStore(repo.database).recoverable(
                principal.owner, conversation_id, scopes
            )
            principal.check()
            return JSONResponse({"leftoverSteers": receipts}, headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def status(request: Request):
        try:
            principal = _principal(runtime, request)
            generation = observable(request, principal, store())
            return JSONResponse(_body(generation), headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def pending_action(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation, admission = owned(request, principal, repo)
            require_admission(principal, admission)
            pending = ApprovalClaimStore(repo.database).pending(
                principal.owner, generation.run_id
            )
            return JSONResponse({"pendingAction": pending}, headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def resolve_action(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation, admission = owned(request, principal, repo)
            require_admission(principal, admission)
            payload = await request.json()
            if not isinstance(payload, dict) or not isinstance(
                payload.get("actionId"), str
            ):
                raise ValueError("Expected action identity")
            if generation.status != "requires_action":
                raise KeyError("No pending human action")
            if not await generation_supervisor(runtime).wait_idle(
                principal.owner, generation.run_id
            ):
                return JSONResponse(
                    {
                        "error": "Generation is still suspending; retry the resolution"
                    },
                    status_code=409,
                    headers=_HEADERS,
                )
            require_admission(principal, admission)
            claims = ApprovalClaimStore(repo.database)
            if payload.get("type") == "tool_approval":
                resolutions = payload.get("resolutions")
                if not isinstance(resolutions, list):
                    raise ValueError("Expected approval resolutions")
                claims.claim(
                    principal.owner,
                    generation.run_id,
                    payload["actionId"],
                    resolutions,
                )
            elif payload.get("type") == ASK_USER_QUESTION_TOOL_NAME:
                claims.claim_question(
                    principal.owner,
                    generation.run_id,
                    payload["actionId"],
                    payload,
                )
            else:
                raise ValueError("Unknown human action type")
            current = repo.get(principal.owner, generation.run_id)
            if current is None:
                raise KeyError("Generation not found")
            try:
                launch(principal, repo, current, admission)
            except GenerationCapacityExceeded:
                # Resolution is committed exactly once. Explicit attach can
                # resume it when capacity is available; do not replay a claim.
                return JSONResponse(
                    {
                        **_body(current),
                        "resolved": True,
                        "error": "Generation host capacity reached; attach to resume",
                    },
                    status_code=429,
                    headers=_HEADERS,
                )
            return JSONResponse(
                {**_body(current), "resolved": True},
                status_code=202,
                headers=_HEADERS,
            )
        except (KeyError, ValueError, TypeError, PermissionError) as error:
            return failure(error)

    async def abort(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation, admission = owned(request, principal, repo)
            require_admission(principal, admission)
            if not ApprovalClaimStore(repo.database).abort_root(
                principal.owner, generation.run_id
            ):
                return JSONResponse(
                    {"error": "Generation is not active"},
                    status_code=409,
                    headers=_HEADERS,
                )
            generation_supervisor(runtime).wake_cleanup()
            generation_supervisor(runtime).cancel(
                principal.owner, generation.run_id
            )
            current = repo.get(principal.owner, generation.run_id)
            if current is None:
                raise KeyError("Generation not found")
            return JSONResponse(
                {**_body(current), "success": True}, headers=_HEADERS
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def steering(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation, admission = owned(request, principal, repo)
            require_admission(principal, admission)
            steers = SteeringStore(repo.database)
            if request.method == "GET":
                return JSONResponse(
                    steers.public_queue(principal.owner, generation.run_id),
                    headers=_HEADERS,
                )
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected steering object")
            for key, value in (
                ("conversationId", generation.conversation_id),
                ("generationCreatedAt", generation.generation_created_at),
            ):
                if key in payload and payload[key] != value:
                    raise SteerRejection(409, "RUN_REPLACED")
                payload[key] = value
            operation = request.path_params.get("operation")
            if operation is None:
                result = steers.enqueue(
                    principal.owner,
                    payload,
                    preempt_capable=True,
                    expected_run_id=generation.run_id,
                )
            elif operation in {"arm", "cancel"}:
                result = steers.mutate(
                    principal.owner,
                    payload,
                    arm=operation == "arm",
                    preempt_capable=True,
                    expected_run_id=generation.run_id,
                )
            else:
                raise KeyError("Unknown steering operation")
            return JSONResponse(result, headers=_HEADERS)
        except SteerRejection as error:
            return JSONResponse(
                error.body, status_code=error.status, headers=_HEADERS
            )
        except (KeyError, ValueError, TypeError, PermissionError) as error:
            return failure(error)

    async def events(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            generation = observable(request, principal, repo)
            after = int(
                request.query_params.get(
                    "after", request.headers.get("last-event-id", "0")
                )
            )
            if after < 0 or after > 2**63 - 1:
                raise ValueError("Invalid SSE cursor")
            protocol = request_protocol(
                request, stored_version=generation.protocol_version
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

        async def stream():
            cursor = after
            heartbeat = time.monotonic()
            try:
                while True:
                    principal.check()
                    batch = repo.events(
                        principal.owner, generation.run_id, cursor
                    )
                    for seq, event in batch:
                        principal.check()
                        cursor = seq
                        if event.get("event") == "attachment":
                            data = event.get("data")
                            if not isinstance(data, dict):
                                continue
                            if (
                                data.get("type") != "memory"
                                and "shell:read" not in principal.scopes
                            ):
                                continue
                            with repo.database.read_snapshot() as db:
                                live = replay_tool_attachment(
                                    db,
                                    principal.owner,
                                    generation.run_id,
                                    event,
                                )
                            if live is None:
                                continue
                            event = live
                            principal.check()
                        yield f"id: {seq}\ndata: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"
                    current = repo.get(principal.owner, generation.run_id)
                    if current is None or (
                        current.status in _TERMINAL and not batch
                    ):
                        return
                    if time.monotonic() - heartbeat >= 12:
                        yield ": heartbeat\n\n"
                        heartbeat = time.monotonic()
                    if not batch:
                        await asyncio.sleep(0.15)
            except PermissionError:
                return

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                **_HEADERS,
                "X-LibreChat-Generation-Protocol": str(protocol),
            },
        )

    async def request_live_compaction(request: Request):
        try:
            principal = _principal(runtime, request)
            payload = await request.json()
            conversation_id = (
                payload.get("conversationId")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(conversation_id, str) or not conversation_id:
                raise ValueError("Invalid conversation ID")
            repo = store()
            endpoints = (
                WorkspaceRepository(repo.database).setting(
                    principal.owner, "endpoints", {}
                )
                or {}
            )
            summarization = (
                endpoints.get("summarization")
                if isinstance(endpoints, dict)
                else None
            )
            if (
                isinstance(summarization, dict)
                and summarization.get("enabled") is False
            ):
                return JSONResponse(
                    {"error": "Compaction is disabled"},
                    status_code=403,
                    headers=_HEADERS,
                )
            if "parentMessageId" in payload:
                conversation = WorkspaceRepository(repo.database).conversation(
                    principal.owner, conversation_id
                )
                if conversation is None:
                    raise KeyError("Conversation not found")
                current = repo.latest(principal.owner, conversation_id)
                if current is not None and current.status in {
                    "running",
                    "requires_action",
                }:
                    return active_compaction_receipt(
                        principal.owner, repo, current
                    )
                anchor = payload["parentMessageId"]
                if not isinstance(anchor, str) or not anchor:
                    raise ValueError("Compaction requires an existing message")
                manual_payload = {
                    "conversationId": conversation_id,
                    "parentMessageId": anchor,
                    "compact": True,
                    "text": "",
                    "endpoint": conversation.get("endpoint") or "agents",
                    "model": conversation.get("model"),
                    "agent_id": conversation.get("agent_id"),
                    "clientRequestId": payload.get("clientRequestId"),
                }
                return await admit_generation(
                    request, manual_payload, compaction_receipt=True
                )
            try:
                receipt = repo.request_live_compaction(
                    principal.owner, conversation_id
                )
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc)}, status_code=409, headers=_HEADERS
                )
            return JSONResponse(receipt, status_code=202, headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def active_compaction_status(request: Request):
        try:
            principal = _principal(runtime, request)
            conversation_id = request.query_params.get("conversationId")
            if not conversation_id:
                raise ValueError("Invalid conversation ID")
            repo = store()
            return JSONResponse(
                repo.active_compaction(principal.owner, conversation_id),
                headers=_HEADERS,
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def live_compaction_status(request: Request):
        try:
            principal = _principal(runtime, request)
            repo = store()
            result = repo.compaction_result(
                principal.owner,
                request.path_params["run_id"],
                request.path_params["request_id"],
            )
            return JSONResponse(result, headers=_HEADERS)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    return [
        Route(_PREFIX, start, methods=["POST"]),
        Route(_PREFIX + "/active", discover, methods=["GET"]),
        Route(_PREFIX + "/compact", request_live_compaction, methods=["POST"]),
        Route(_PREFIX + "/compact", active_compaction_status, methods=["GET"]),
        Route(
            _PREFIX + "/compact/{run_id}/{request_id}",
            live_compaction_status,
            methods=["GET"],
        ),
        Route(
            _PREFIX + "/conversation/{conversation_id}",
            discover,
            methods=["GET"],
        ),
        Route(
            _PREFIX + "/conversation/{conversation_id}/steering-recovery",
            steering_recovery,
            methods=["GET"],
        ),
        Route(_PREFIX + "/{run_id}", status, methods=["GET"]),
        Route(_PREFIX + "/{run_id}/attach", attach, methods=["POST"]),
        Route(_PREFIX + "/{run_id}/events", events, methods=["GET"]),
        Route(_PREFIX + "/{run_id}/action", pending_action, methods=["GET"]),
        Route(_PREFIX + "/{run_id}/action", resolve_action, methods=["POST"]),
        Route(_PREFIX + "/{run_id}/abort", abort, methods=["POST"]),
        Route(
            _PREFIX + "/{run_id}/steering", steering, methods=["GET", "POST"]
        ),
        Route(
            _PREFIX + "/{run_id}/steering/{operation}",
            steering,
            methods=["POST"],
        ),
    ]
