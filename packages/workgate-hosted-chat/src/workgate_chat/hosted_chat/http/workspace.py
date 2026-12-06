"""Owner-scoped native workspace transport; execution writes remain private."""

import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from workgate_chat.hosted_chat.memory.memory import memory_config
from workgate_chat.hosted_chat.providers.sampling import validate_sampling
from workgate_chat.hosted_chat.storage.bookmarks import (
    BookmarkConflict,
    Bookmarks,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_control.control.runtime import ControlRuntime
from workgate_control.ui.http.routes import (
    UI_API_PREFIX,
    ui_csrf_cookie_for_request,
)

from ..plugin_state import generation_supervisor
from . import _HEADERS, _principal

_PREFIX = UI_API_PREFIX + "/chat"
type Identifier = Annotated[str, Field(min_length=1, max_length=200)]
type ShortText = Annotated[str, Field(min_length=1, max_length=500)]


class _ConversationChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: ShortText = "New chat"
    projectId: Identifier | None = None
    agent_id: Identifier | None = None
    model: Identifier | None = None
    endpoint: Identifier | None = None
    isArchived: bool = False
    pinned: bool = False
    tags: list[Identifier] = Field(default_factory=list, max_length=100)
    lsmSampling: dict = Field(default_factory=dict)


class _ProjectChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[str, Field(min_length=1, max_length=160)] = "New project"
    description: Annotated[str, Field(max_length=4000)] = ""
    color: Annotated[str, Field(max_length=80)] | None = None


class _ProjectAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    projectId: Identifier | None


class _UnreadChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    unread: bool
    expected: Annotated[str, Field(max_length=200)] | None = None


def _query(request: Request) -> dict:
    query = request.query_params
    result = {}
    for key, maximum in (("search", 1000), ("cursor", 4096)):
        value = query.get(key)
        if value is not None:
            if len(value) > maximum:
                raise ValueError("Invalid workspace query")
            result[key] = value
    if "limit" in query:
        limit = int(query["limit"])
        if not 1 <= limit <= 200:
            raise ValueError("Invalid workspace page size")
        result["limit"] = limit
    return result


def _bool(request: Request, key: str) -> bool:
    value = request.query_params.get(key, "false")
    if value not in {"true", "false"}:
        raise ValueError("Invalid boolean filter")
    return value == "true"


def _validate_pinned_preferences(payload: dict) -> None:
    """Keep reserved sidebar records usable by every retained React reader."""
    if "favorites" in payload:
        favorites = payload["favorites"]
        if not isinstance(favorites, list) or len(favorites) > 50:
            raise ValueError("Invalid favorites")
        for favorite in favorites:
            if (
                not isinstance(favorite, dict)
                or set(favorite)
                not in ({"agentId"}, {"spec"}, {"model", "endpoint"})
                or not all(
                    isinstance(value, str) and 0 < len(value) <= 500
                    for value in favorite.values()
                )
            ):
                raise ValueError("Invalid favorite")
    if "pinnedOrder" in payload:
        order = payload["pinnedOrder"]
        if not isinstance(order, list) or not all(
            isinstance(value, str) and 0 < len(value) <= 2000 for value in order
        ):
            raise ValueError("Invalid pinned order")


def hosted_chat_workspace_routes(runtime: ControlRuntime) -> list[Route]:
    async def repo(request: Request):
        payload = (
            await request.json()
            if request.method in {"POST", "PATCH", "PUT"}
            else None
        )
        principal = _principal(runtime, request)
        principal.check()
        return (
            principal.owner,
            WorkspaceRepository(SQLiteDatabase(runtime.config.state_dir)),
            payload,
        )

    def response(value, *, created=False):
        if value is None or value is False:
            return JSONResponse(
                {"error": "Workspace resource not found"},
                status_code=404,
                headers=_HEADERS,
            )
        return JSONResponse(
            value if value is not True else {"success": True},
            status_code=201 if created else 200,
            headers=_HEADERS,
        )

    def failure(error):
        status = (
            404
            if isinstance(error, KeyError)
            else 409
            if isinstance(error, BookmarkConflict)
            else 403
            if isinstance(error, PermissionError)
            else 400
        )
        return JSONResponse(
            {
                "error": {
                    400: "Invalid workspace request",
                    403: "Workspace operation denied",
                    404: "Workspace resource not found",
                    409: "Bookmark already exists",
                }[status]
            },
            status_code=status,
            headers=_HEADERS,
        )

    async def session(request: Request):
        try:
            principal = _principal(runtime, request)
            principal.check()
            workspace = WorkspaceRepository(
                SQLiteDatabase(runtime.config.state_dir)
            )
            return response(
                {
                    "memoryAvailable": memory_config(workspace, principal.owner)
                    is not None,
                    "owner": principal.owner,
                    "scopes": sorted(principal.scopes),
                    "authMode": runtime.config.auth_mode,
                    "nativeUiPath": runtime.config.ui_path,
                    "csrfCookieName": ui_csrf_cookie_for_request(request),
                }
            )
        except (ValueError, PermissionError) as error:
            return failure(error)

    async def capabilities(request: Request):
        try:
            owner, workspace, _ = await repo(request)
            if request.query_params.get("owner") != owner:
                raise PermissionError("Capability owner changed")
            settings = workspace.setting(owner, "endpoints", {})
            options = (
                settings.get("summarization")
                if isinstance(settings, dict)
                else None
            )
            return response(
                {
                    "compactionEnabled": not (
                        isinstance(options, dict)
                        and options.get("enabled") is False
                    )
                }
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def preferences(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            # The expected owner is a race guard, never an identity selector.
            if request.query_params.get("owner") != owner:
                raise PermissionError("Preference owner changed")
            key = "workspace.preferences"
            if request.method == "GET":
                return response(workspace.setting(owner, key, {}))
            if (
                not isinstance(payload, dict)
                or len(payload) > 256
                or any(
                    not isinstance(name, str)
                    or not 1 <= len(name) <= 160
                    or name in {"__proto__", "constructor", "prototype"}
                    for name in payload
                )
            ):
                raise ValueError("Invalid workspace preferences")
            _validate_pinned_preferences(payload)
            # Reject non-JSON numeric values before persisting a patch.
            json.dumps(payload, allow_nan=False)
            return response(
                workspace.merge_setting(
                    owner, key, payload, max_bytes=64 * 1024
                )
            )
        except (KeyError, ValueError, PermissionError, RecursionError) as error:
            return failure(error)

    async def conversations(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if request.method == "POST":
                changes = _ConversationChanges.model_validate(
                    payload
                ).model_dump(exclude_unset=True)
                if "lsmSampling" in changes:
                    changes["lsmSampling"] = validate_sampling(
                        changes["lsmSampling"]
                    )
                return response(
                    workspace.create_conversation(owner, changes), created=True
                )
            filters = _query(request)
            filters["archived"] = _bool(request, "archived")
            filters["pinned"] = _bool(request, "pinned")
            project = request.query_params.get("projectId")
            tags = request.query_params.getlist("tag")
            if (
                (project is not None and len(project) > 200)
                or len(tags) > 100
                or any(not tag or len(tag) > 200 for tag in tags)
            ):
                raise ValueError("Invalid workspace filter")
            return response(
                workspace.conversations(
                    owner,
                    project_id=project,
                    tags=tags,
                    sort_by=request.query_params.get("sortBy", "updatedAt"),
                    sort_direction=request.query_params.get(
                        "sortDirection", "desc"
                    ),
                    **filters,
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def conversation(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            cid = request.path_params["conversation_id"]
            if request.method == "GET":
                return response(workspace.conversation(owner, cid))
            if request.method == "DELETE":
                value = workspace.delete_conversation(
                    owner, cid, require_idle=True
                )
                if value:
                    generation_supervisor(runtime).wake_cleanup()
                return response(value)
            changes = _ConversationChanges.model_validate(payload).model_dump(
                exclude_unset=True
            )
            if "lsmSampling" in changes:
                changes["lsmSampling"] = validate_sampling(
                    changes["lsmSampling"]
                )
            result = workspace.update_conversation(owner, cid, changes)
            if result is not None and (
                "projectId" in changes or "agent_id" in changes
            ):
                generation_supervisor(runtime).wake_cleanup()
            return response(result)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def messages(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if request.query_params.get("compact") == "1":
                return response(
                    workspace.compact_message_history(
                        owner, request.path_params["conversation_id"]
                    )
                )
            query = _query(request)
            query.pop("search", None)
            return response(
                workspace.messages(
                    owner, request.path_params["conversation_id"], **query
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def message_bodies(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if not isinstance(payload, dict):
                raise ValueError("Expected 1 to 100 message ids")
            ids = payload.get("messageIds")
            if (
                not isinstance(ids, list)
                or not 1 <= len(ids) <= 100
                or not all(
                    isinstance(mid, str) and 0 < len(mid) <= 256 for mid in ids
                )
            ):
                raise ValueError("Expected 1 to 100 message ids")
            return response(
                workspace.message_bodies(
                    owner, request.path_params["conversation_id"], ids
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def message(request: Request):
        try:
            owner, workspace, _ = await repo(request)
            cid = request.path_params["conversation_id"]
            mid = request.path_params["message_id"]
            if request.method == "DELETE":
                removed = workspace.delete_message_turn(owner, cid, mid)
                return response({"deletedMessageIds": removed})
            return response(workspace.message(owner, cid, mid))
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def message_bookmarks(request: Request):
        try:
            owner, workspace, _ = await repo(request)
            return response(workspace.list_message_bookmarks(owner))
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def message_bookmark(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            mid = request.path_params["message_id"]
            if request.method == "DELETE":
                return response(workspace.delete_message_bookmark(owner, mid))
            if not isinstance(payload, dict):
                raise ValueError("Invalid bookmark payload")
            return response(
                workspace.save_message_bookmark(
                    owner, mid, title=payload.get("title")
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def search(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            query = _query(request)
            return response(
                workspace.search_message_page(
                    owner, query.pop("search", ""), **query
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def projects(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if request.method == "POST":
                changes = _ProjectChanges.model_validate(payload).model_dump(
                    exclude_unset=True
                )
                if "name" not in changes:
                    raise ValueError("Project name required")
                return response(
                    workspace.create_project(owner, **changes), created=True
                )
            return response(
                workspace.projects(
                    owner,
                    sort_by=request.query_params.get("sortBy", "updatedAt"),
                    sort_direction=request.query_params.get(
                        "sortDirection", "desc"
                    ),
                    **_query(request),
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def project(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            pid = request.path_params["project_id"]
            if request.method == "GET":
                return response(workspace.project(owner, pid))
            if request.method == "DELETE":
                value = workspace.delete_project(owner, pid)
                if value:
                    generation_supervisor(runtime).wake_cleanup()
                return response(value)
            changes = _ProjectChanges.model_validate(payload).model_dump(
                exclude_unset=True
            )
            return response(workspace.update_project(owner, pid, changes))
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def assign_project(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            change = _ProjectAssignment.model_validate(payload)
            result = workspace.assign_project(
                owner,
                request.path_params["conversation_id"],
                change.projectId,
            )
            if result["previousProjectId"] != result["projectId"]:
                generation_supervisor(runtime).wake_cleanup()
            return response(result)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def unread(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if request.method == "GET":
                return response({"unread": workspace.unread(owner)})
            cid = request.path_params["conversation_id"]
            change = _UnreadChange.model_validate(payload)
            return response(
                {
                    "conversationId": cid,
                    "marker": workspace.set_unread(
                        owner,
                        cid,
                        unread=change.unread,
                        expected=change.expected,
                    ),
                }
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def tags(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            bookmarks = Bookmarks(workspace.database)
            if request.method == "GET":
                return response(bookmarks.list(owner))
            if not isinstance(payload, dict):
                raise ValueError("Invalid bookmark")
            return response(bookmarks.create(owner, payload), created=True)
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def tag(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            bookmarks = Bookmarks(workspace.database)
            name = request.path_params["tag"]
            if request.method == "DELETE":
                return response(bookmarks.delete(owner, name))
            if not isinstance(payload, dict):
                raise ValueError("Invalid bookmark")
            return response(bookmarks.update(owner, name, payload))
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    async def conversation_tags(request: Request):
        try:
            owner, workspace, payload = await repo(request)
            if not isinstance(payload, dict):
                raise ValueError("Invalid bookmark assignment")
            return response(
                Bookmarks(workspace.database).assign(
                    owner,
                    request.path_params["conversation_id"],
                    payload.get("tags"),
                )
            )
        except (KeyError, ValueError, PermissionError) as error:
            return failure(error)

    return [
        Route(_PREFIX + "/session", session, methods=["GET"]),
        Route(_PREFIX + "/capabilities", capabilities, methods=["GET"]),
        Route(_PREFIX + "/preferences", preferences, methods=["GET", "PATCH"]),
        Route(_PREFIX + "/tags", tags, methods=["GET", "POST"]),
        Route(_PREFIX + "/tags/list", tags, methods=["GET"]),
        Route(
            _PREFIX + "/tags/convo/{conversation_id}",
            conversation_tags,
            methods=["PUT"],
        ),
        Route(_PREFIX + "/tags/{tag:path}", tag, methods=["PUT", "DELETE"]),
        Route(
            _PREFIX + "/conversations", conversations, methods=["GET", "POST"]
        ),
        Route(_PREFIX + "/conversations/unread", unread, methods=["GET"]),
        Route(
            _PREFIX + "/conversations/{conversation_id}",
            conversation,
            methods=["GET", "PATCH", "DELETE"],
        ),
        Route(
            _PREFIX + "/conversations/{conversation_id}/messages",
            messages,
            methods=["GET"],
        ),
        Route(
            _PREFIX
            + "/conversations/{conversation_id}/messages/history-bodies",
            message_bodies,
            methods=["POST"],
        ),
        Route(
            _PREFIX + "/conversations/{conversation_id}/messages/{message_id}",
            message,
            methods=["GET", "DELETE"],
        ),
        Route(
            _PREFIX + "/conversations/{conversation_id}/unread",
            unread,
            methods=["POST"],
        ),
        Route(_PREFIX + "/messages/search", search, methods=["GET"]),
        Route(
            _PREFIX + "/message-bookmarks",
            message_bookmarks,
            methods=["GET"],
        ),
        Route(
            _PREFIX + "/message-bookmarks/{message_id}",
            message_bookmark,
            methods=["PUT", "DELETE"],
        ),
        Route(_PREFIX + "/projects", projects, methods=["GET", "POST"]),
        Route(
            _PREFIX + "/projects/conversations/{conversation_id}",
            assign_project,
            methods=["PUT"],
        ),
        Route(
            _PREFIX + "/projects/{project_id}",
            project,
            methods=["GET", "PATCH", "DELETE"],
        ),
    ]
