"""Private native tool node for the checkpointed Hosted Chat Agent loop."""

import copy
import json
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Protocol

from workgate_chat.hosted_chat.actions.action_effects import (
    ACTION_CAPABILITY,
    ActionEffects,
    OAuthAuthorizationRequired,
)
from workgate_chat.hosted_chat.actions.action_oauth_flow import (
    ActionOAuthFlows,
    callback_uri,
)
from workgate_chat.hosted_chat.actions.action_spec import is_action_tool
from workgate_chat.hosted_chat.agents.agent_resources import (
    agent_context_messages,
    context_file_ids,
    with_agent_context,
)
from workgate_chat.hosted_chat.agents.agent_runtime import (
    AgentContext,
    AgentLoopState,
    AgentSuspended,
    ToolBatchOutput,
)
from workgate_chat.hosted_chat.agents.agents import AgentRepository
from workgate_chat.hosted_chat.approvals.approval_claims import (
    ApprovalClaimStore,
)
from workgate_chat.hosted_chat.approvals.approval_settings import (
    call_decision,
    effective_mode,
)
from workgate_chat.hosted_chat.artifact_prompts import (
    artifact_mode,
    generate_artifacts_prompt,
)
from workgate_chat.hosted_chat.attachments.message_media import (
    project_message_media,
)
from workgate_chat.hosted_chat.content_filters import (
    filtered_tool_output,
    filters_from_snapshot,
    inspect_content,
    model_message_fragments,
    tool_fragments,
    validate_agent_instructions,
    validate_model_parameters,
    validate_tool_arguments,
)
from workgate_chat.hosted_chat.graph.graph_human_request import (
    GraphHumanActionRequested,
    GraphHumanRequest,
)
from workgate_chat.hosted_chat.graph.graph_member_scope import GraphMemberScope
from workgate_chat.hosted_chat.graph.graph_runtime import GraphActivation
from workgate_chat.hosted_chat.graph.loop_checkpoint import OwnedLoopCheckpoint
from workgate_chat.hosted_chat.graph.loop_receipts import (
    execute_checkpointed_batch,
)
from workgate_chat.hosted_chat.memory.memory import (
    MEMORY_TOOL_USAGE_GUARD,
    MemoryRepository,
)
from workgate_chat.hosted_chat.memory.memory_protection import (
    MemoryContentBlocked,
)
from workgate_chat.hosted_chat.memory.memory_tools import (
    MEMORY_TOOLS,
    execute_memory_call,
)
from workgate_chat.hosted_chat.memory.memory_tools import (
    definitions as memory_definitions,
)
from workgate_chat.hosted_chat.memory.memory_tools import (
    validate_call as validate_memory_call,
)
from workgate_chat.hosted_chat.prompt_snapshots import automatic_context
from workgate_chat.hosted_chat.providers.provider_common import (
    ModelToolCall,
    complete_tool_batch,
)
from workgate_chat.hosted_chat.skills.managed_skill_runtime import (
    SKILL_TOOLS,
    managed_catalog,
    managed_result,
    skill_definitions,
    skill_history_fragments,
    validate_skill_call,
)
from workgate_chat.hosted_chat.skills.manual_skills import manual_context
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.subagents.detached_task_controls import (
    CHECK_BACKGROUND_TASK,
)
from workgate_chat.hosted_chat.subagents.durable_tasks import (
    DurableTaskRepository,
    NativeTaskPreDispatchDenied,
)
from workgate_chat.hosted_chat.subagents.handoff import (
    build_handoff_command,
    handoff_edge_for_call,
    handoff_tools,
    is_transfer_tool,
)
from workgate_chat.hosted_chat.subagents.subagent_scope import (
    DetachedExecutionScope,
    SubagentGraphScope,
    SubagentScope,
    detached_root_scope,
)
from workgate_chat.hosted_chat.subagents.subagents import SUBAGENT_TOOL_NAME
from workgate_chat.hosted_chat.tools.ask_user_tools import (
    ASK_USER_QUESTION_TOOL_NAME,
    ASK_USER_TOOLS,
    build_ask_user_payload,
)
from workgate_chat.hosted_chat.tools.machine_permissions import (
    effective_machine_access,
    require_machine_scope,
)
from workgate_chat.hosted_chat.tools.mcp_projection import (
    native_tool_history_message,
)
from workgate_chat.hosted_chat.tools.sleep_tool import (
    SLEEP_TOOL_NAME,
    SLEEP_TOOLS,
    invoke_sleep,
    sleep_seconds,
)
from workgate_chat.hosted_chat.tools.tool_attachment_publication import (
    TOOL_NAME as ATTACHMENT_TOOL,
)
from workgate_chat.hosted_chat.tools.tool_attachment_publication import (
    ToolAttachmentPublication,
)
from workgate_chat.hosted_chat.web.web_document_cache import web_fetch
from workgate_chat.hosted_chat.web.web_documents import (
    WEB_FETCH_TOOL,
    validate_fetch,
)
from workgate_chat.hosted_chat.web.web_research import (
    WEB_SEARCH_CAPABILITY,
    WEB_SEARCH_TOOL,
    WebResearchError,
    effective_web_preference,
    validate_search,
    web_search,
)
from workgate_control.control.runtime import ControlRuntime

from .external_mcp import (
    EXTERNAL_MCP_CALL_TOOL,
    EXTERNAL_MCP_READ_TOOLS,
    EXTERNAL_MCP_TOOLS,
    authorize_external_mcp_receipt,
    execute_external_mcp_call,
    execute_external_mcp_read,
    external_mcp_definitions,
    validate_external_mcp_call,
)
from .installed_skills import installed_catalog, installed_result
from .native_creation import _grant, _registered
from .native_dispatch import NativeToolDispatcher, _selected_tools
from .tool_attachments import (
    PublishAttachmentRequest,
    attachment_definition,
    publication_result,
    publish_native_attachment,
)

_WEB_TOOLS = frozenset({WEB_SEARCH_CAPABILITY, "web_fetch"})
_DELEGATION_TOOLS = frozenset({SUBAGENT_TOOL_NAME, CHECK_BACKGROUND_TASK})


class Delegation(Protocol):
    def definitions(self) -> list[dict]: ...
    def validate(self, call: ModelToolCall) -> None: ...
    def authorize_receipt(
        self, node: NativeLoopToolNode, call: ModelToolCall, record: dict
    ) -> None: ...
    async def invoke(
        self,
        node: NativeLoopToolNode,
        call: ModelToolCall,
        context: AgentContext,
        authorize_effects: Callable[
            [list[ModelToolCall], AgentLoopState], Awaitable[None]
        ]
        | None,
    ) -> tuple[dict, dict]: ...


class NativeLoopToolNode:
    """Compose native dispatch and durable replay without a generic MCP fallback.

    The foreground caller must supply the live principal/grant check and run
    the content-policy hook before executing native effects. Approval claims
    are evaluated against the live owner settings inside the receipt edge.
    """

    def __init__(
        self,
        runtime: ControlRuntime,
        repository: DurableTaskRepository,
        checkpoint: OwnedLoopCheckpoint,
        *,
        allowed_tools: Collection[str],
        scopes: set[str],
        expires: int | None,
        task_machine: str | None,
        check_grant: Callable[[], None],
        activation: GraphActivation | None = None,
        delegation: Delegation | None = None,
    ) -> None:
        self.runtime = runtime
        self.repository = repository
        self.checkpoint = checkpoint
        self.allowed_tools = frozenset(allowed_tools)
        self.scopes = frozenset(scopes)
        self.expires = expires
        self.task_machine = task_machine
        self._check_grant = check_grant
        self.activation = activation
        self.delegation = delegation
        if (
            (activation is not None and activation.scope != checkpoint.scope)
            or repository.scope != checkpoint.scope
            or repository.database.path != checkpoint.lease.database.path
            or repository.database.root
            != runtime.config.state_dir / "hosted-chat"
        ):
            raise PermissionError(
                "Native node does not belong to checkpoint database"
            )

        detached = detached_root_scope(checkpoint.scope)
        if detached is not None and task_machine != (
            detached.disclosure_access or {}
        ).get("task_machine"):
            raise PermissionError(
                "Detached task machine differs from admission"
            )
        self.native = NativeToolDispatcher(runtime)
        try:
            callback_uri(runtime.config.base_url or "")
            oauth_enabled = True
        except ValueError:
            oauth_enabled = False
        self.actions = ActionEffects(
            checkpoint,
            current_grant=self.current_grant,
            oauth_enabled=oauth_enabled,
        )

    def current_grant(self) -> tuple[set[str], int | None]:
        self.checkpoint.assert_current()
        self._check_grant()
        scopes, expires = _grant(
            self.runtime,
            self.checkpoint.lease.owner,
            set(self.scopes),
            self.expires,
        )
        if expires is not None and expires <= time.time():
            raise PermissionError("Native tool grant expired")
        if not self.scopes.issubset(scopes):
            raise PermissionError("Native tool principal grant was reduced")
        return self.repository.cap_grant(scopes, expires)

    def _question_enabled(self, agent: dict | None) -> bool:
        # Ask User is enabled by default for interactive foreground turns and
        # foreground graph members, and disabled for detached/subagent/wakeup turns.
        if (
            isinstance(self.checkpoint.scope, DetachedExecutionScope)
            or self.checkpoint.lease.wakeup_task_id is not None
            or ASK_USER_QUESTION_TOOL_NAME not in self.allowed_tools
        ):
            return False
        if self.checkpoint.scope is None:
            return True
        return self.activation is not None and not isinstance(
            self.checkpoint.scope, SubagentGraphScope
        )

    @staticmethod
    def _validate_question_batch(calls: list[ModelToolCall]) -> None:
        if any(call.name == ASK_USER_QUESTION_TOOL_NAME for call in calls):
            if len(calls) != 1:
                raise ValueError(
                    "Ask User cannot run in parallel with another tool"
                )
            build_ask_user_payload(calls[0].arguments, calls[0].call_id)

    def _handoffs(self) -> tuple[dict, list[dict]]:
        if self.activation is None:
            return {}, []
        self.current_grant()
        lease = self.checkpoint.lease
        agents = AgentRepository(lease.database)
        scope = self.activation.scope
        if isinstance(scope, SubagentGraphScope):
            root = self.activation.graph_root
            if root is not None:
                scope.team.assert_team_root(root)
        else:
            root = agents.get(lease.owner, scope.root_id)
        if root is None:
            raise PermissionError("Graph root Agent is no longer owned")
        tools = handoff_tools(
            lease.owner,
            root,
            agents,
            source_agent_id=self.activation.scope.member_id,
        )
        if tools != self.activation.handoff_tools:
            raise PermissionError(
                "Graph handoff definitions changed during activation"
            )
        return root, tools

    def _transfer(self, call: ModelToolCall, messages: list[dict]) -> dict:
        root, tools = self._handoffs()
        if self.activation is None or self.activation.scope.member_id is None:
            raise PermissionError("Handoff requires a graph activation")
        definition = next(
            (
                tool["function"]
                for tool in tools
                if tool["function"]["name"] == call.name
            ),
            None,
        )
        if definition is None:
            raise PermissionError(
                "Handoff tool is not declared for this activation"
            )
        schema = definition["parameters"]
        if (
            set(call.arguments) - set(schema["properties"])
            or any(
                key not in call.arguments for key in schema.get("required", [])
            )
            or any(
                not isinstance(value, str) for value in call.arguments.values()
            )
        ):
            raise ValueError("Invalid handoff arguments")
        lease = self.checkpoint.lease
        edge = handoff_edge_for_call(
            lease.owner,
            root,
            AgentRepository(lease.database),
            call.name,
            source_agent_id=self.activation.scope.member_id,
        )
        command = build_handoff_command(
            edge,
            self.activation.scope.member_id,
            self.activation.agent.get("name")
            or self.activation.scope.member_id,
            call.name,
            call.arguments,
            call.call_id,
            messages,
        )
        if command is None:
            raise ValueError("Conditional handoff did not select a destination")
        return command

    def _filters(self) -> dict | None:
        with self.repository.database.read_snapshot() as db:
            return filters_from_snapshot(db, self.checkpoint.lease.owner)

    def _validate_calls(self, calls: list[ModelToolCall]) -> None:
        filters = self._filters()
        for call in calls:
            validate_tool_arguments(call.name, call.arguments, filters)

    def _action_tools(self) -> list[dict]:
        if (
            ACTION_CAPABILITY not in self.allowed_tools
            or self.checkpoint.scope is not None
        ):
            return []
        return self.actions.definitions()

    def _external_mcp_tools(self) -> list[dict]:
        scopes, expires = self.current_grant()
        return external_mcp_definitions(
            self.runtime,
            self.repository,
            self.checkpoint.lease,
            scopes=scopes,
            expires=expires,
            include_execute=True,
        )

    def _web_enabled(self) -> bool:
        lease = self.checkpoint.lease
        if (
            WEB_SEARCH_CAPABILITY not in self.allowed_tools
            or self.checkpoint.scope is not None
            or lease.detached_task_id is not None
            or lease.wakeup_task_id is not None
        ):
            return False
        try:
            scopes, expires = self.current_grant()
            require_machine_scope(scopes, "read", expires=expires)
        except PermissionError:
            return False
        with lease.database.read_snapshot() as db:
            row = db.execute(
                "SELECT r.state,r.conversation_id FROM runs r JOIN conversations c ON c.id=r.conversation_id WHERE r.id=? AND c.owner=?",
                (lease.run_id, lease.owner),
            ).fetchone()
            if row is None:
                return False
            state = json.loads(row["state"])
            admission = state.get("nativeAdmission") or {}
            enabled = admission.get("web_search")
            if type(enabled) is not bool or state.get("manualCompaction"):
                return False
            return effective_web_preference(
                db, lease.owner, row["conversation_id"], default=enabled
            )

    def _skill_catalog(self) -> str:
        if not self.allowed_tools >= SKILL_TOOLS:
            return ""
        try:
            scopes, expires = self.current_grant()
            require_machine_scope(scopes, "read", expires=expires)
        except PermissionError:
            return ""
        lease = self.checkpoint.lease
        with lease.database.read_snapshot() as db:
            run = self.repository._run(db, lease)
            conversation_id = str(run["conversation_id"])
            agents = self.repository._agents_for_run(db, run)
        auth_conversation_id, _ = self.repository.tool_context_chain(
            lease, authorization=True
        )

        def _build_catalog() -> str:
            with lease.database.read_snapshot() as db:
                return managed_catalog(
                    db,
                    lease.owner,
                    agents[-1],
                    ancestors=agents[:-1],
                    installed=installed_catalog(
                        self.runtime, db, lease.owner, agents
                    ),
                )

        catalog = automatic_context(
            lease.database,
            lease.owner,
            conversation_id,
            auth_conversation_id,
            agents[-1],
            "skills",
            _build_catalog,
        )
        self.current_grant()
        return catalog

    def _manual_skill_context(self) -> str:
        lease = self.checkpoint.lease
        # Manual selection is limited to the originating root, never a delegate.
        scope = self.checkpoint.scope
        if (
            (
                scope is not None
                and not (
                    isinstance(scope, GraphMemberScope)
                    and scope.member_id == scope.root_id
                )
            )
            or lease.detached_task_id is not None
            or lease.wakeup_task_id is not None
        ):
            return ""
        scopes, expires = self.current_grant()
        with lease.database.read_snapshot() as db:
            run = self.repository._run(db, lease)
            ids = json.loads(run["state"]).get("manualSkills", [])
            if not ids:
                return ""
            require_machine_scope(scopes, "read", expires=expires)
            if not self.allowed_tools >= SKILL_TOOLS:
                raise PermissionError(
                    "Manual Skill capability is no longer admitted"
                )
            agent = self.repository._agents_for_run(db, run)[-1]
            context = manual_context(
                db,
                lease.owner,
                agent,
                ids,
                installed=lambda db, owner, agent, name: installed_result(
                    self.runtime, db, owner, (agent,), name
                ),
            )
        self.current_grant()
        return context

    def _skill_result(self, call: ModelToolCall) -> dict:
        if not self.allowed_tools >= SKILL_TOOLS:
            raise PermissionError("Skill tools are not admitted")
        validate_skill_call(call)
        scopes, expires = self.current_grant()
        require_machine_scope(scopes, "read", expires=expires)
        lease = self.checkpoint.lease
        with lease.database.read_snapshot() as db:
            agents = self.repository._agents_for_run(
                db, self.repository._run(db, lease)
            )
            name = call.arguments["name"]
            path = call.arguments.get("path")
            if name.startswith("managed/"):
                result = managed_result(
                    db,
                    lease.owner,
                    agents[-1],
                    name,
                    path=path,
                    ancestors=agents[:-1],
                )
            else:
                result = installed_result(
                    self.runtime, db, lease.owner, agents, name, path=path
                )
        self.current_grant()
        return {
            "content": [
                {"type": "text", "text": json.dumps(result, ensure_ascii=False)}
            ]
        }

    def _memory_tools(self) -> list[dict]:
        if not self.allowed_tools >= MEMORY_TOOLS:
            return []
        return memory_definitions(self.checkpoint)

    def _attachment_enabled(self) -> bool:
        lease = self.checkpoint.lease
        if (
            self.checkpoint.scope is not None
            or lease.wakeup_task_id is not None
            or lease.detached_task_id is not None
            or ATTACHMENT_TOOL not in self.allowed_tools
        ):
            return False
        scopes, expires = self.current_grant()
        _, agents = self.repository.tool_context_chain(lease)
        try:
            require_machine_scope(scopes, "write", expires=expires)
        except PermissionError:
            return False
        # Like native file reads, do not advertise an unusable tool when no
        # Executor is readable. The schema also consumes provider context.
        return ATTACHMENT_TOOL in _selected_tools(
            agents, self.allowed_tools
        ) and bool(self._effective_receipt_access(scopes, expires)["machines"])

    def _attachment_request(
        self, call: ModelToolCall
    ) -> tuple[PublishAttachmentRequest, Callable[[], None]]:
        if not self._attachment_enabled():
            raise PermissionError(
                "Private attachment publication is not selected"
            )
        request = PublishAttachmentRequest.model_validate(call.arguments)
        lease = self.checkpoint.lease
        machine = self.repository.resolve_session_executor(
            lease, request.session_id
        )

        def authorize() -> None:
            if not self._attachment_enabled():
                raise PermissionError(
                    "Private attachment publication is no longer selected"
                )
            scopes, expires = self.current_grant()
            self.repository.authorize_session_read(
                lease,
                request.session_id,
                machine=machine,
                scopes=scopes,
                expires=expires,
                registered=_registered(self.runtime),
            )
            record = self.runtime.session_coordinator.require_session_status(
                request.session_id, {"active"}
            )
            if str(record.executor_id) != machine:
                raise PermissionError(
                    "Native attachment Session binding mismatch"
                )
            self._validate_calls([call])

        authorize()
        return request, authorize

    def _attachment_replay_request(self, call: ModelToolCall) -> ModelToolCall:
        claim = ApprovalClaimStore(self.repository.database).approved_batch(
            self.checkpoint
        )
        if claim is not None:
            for entry in claim.entries:
                if entry.call_id == call.call_id:
                    if entry.decision["type"] not in {"approve", "edit"}:
                        raise PermissionError(
                            "Attachment publication was not approved"
                        )
                    return entry.tool_call()
        return call

    def _resource_agent(self, db, state: AgentLoopState) -> dict:
        """Recheck the exact admitted Agent revision before reading documents."""
        lease = self.checkpoint.lease
        context = state.context.agent or {}
        scope = self.checkpoint.scope
        if scope is not None:
            live = scope.resolve(db, lease)[-1]
            identity = scope.member_id
            admitted_revision = (live or {}).get("_version", 1)
        else:
            lease.assert_current(db)
            run = db.execute(
                "SELECT r.agent_id,r.state FROM runs r JOIN conversations c ON c.id=r.conversation_id "
                "WHERE r.id=? AND c.owner=?",
                (lease.run_id, lease.owner),
            ).fetchone()
            if run is None:
                raise PermissionError("Resource generation is no longer owned")
            identity = run["agent_id"]
            admitted_revision = json.loads(run["state"]).get("agentRevision")
            row = db.execute(
                "SELECT config FROM agents WHERE id=? AND owner=?",
                (identity, lease.owner),
            ).fetchone()
            live = json.loads(row["config"]) if row else None
        version = context.get("version", context.get("_version", 1))
        if (
            live is None
            or identity != context.get("id")
            or version != admitted_revision
            or live.get("_version", 1) != version
            or context_file_ids(live) != context_file_ids(context)
        ):
            raise PermissionError("Agent resource revision changed")
        return live

    def project_resource_messages(
        self, state: AgentLoopState, messages: list[dict]
    ) -> list[dict]:
        if not context_file_ids(state.context.agent):
            return messages
        scopes, expires = self.current_grant()
        require_machine_scope(scopes, "read", expires=expires)
        lease = self.checkpoint.lease
        with lease.database.read_snapshot() as db:
            agent = self._resource_agent(db, state)
            documents = agent_context_messages(
                lease.database, db, lease.owner, agent
            )
        self.current_grant()
        return with_agent_context(messages, documents)

    def require_file_grant(self, messages: list[dict]) -> bool:
        if not any(
            message.get("role") == "user" and message.get("files")
            for message in messages
        ):
            return False
        scopes, expires = self.current_grant()
        require_machine_scope(scopes, "read", expires=expires)
        return True

    def project_file_messages(self, messages: list[dict]) -> list[dict]:
        if not self.require_file_grant(messages):
            return messages
        lease = self.checkpoint.lease
        with lease.database.read_snapshot() as db:
            lease.assert_current(db)
            projected = project_message_media(
                lease.database, db, lease.owner, messages
            )
        self.current_grant()
        return projected

    def _project_scoped_artifact_prompt(
        self, state: AgentLoopState, agent: dict | None
    ) -> list[dict]:
        scope = self.checkpoint.scope
        # Foreground root instructions already include the immutable admitted
        # mode. Never inherit that root override into another Agent.
        if scope is None or (
            isinstance(scope, GraphMemberScope)
            and scope.member_id == scope.root_id
        ):
            return state.messages
        mode = artifact_mode({}, state.context.agent)
        live_mode = artifact_mode({}, agent)
        if mode != live_mode:
            raise PermissionError("Scoped Agent artifact mode changed")
        if not mode:
            return state.messages
        prompt = generate_artifacts_prompt(state.context.profile.provider, mode)
        if prompt is None:
            return state.messages
        # Keep the canonical transcript and graph prefix immutable. Only
        # the provider sees the generated system instruction.
        index = 0
        while (
            index < len(state.messages)
            and state.messages[index].get("role") == "system"
        ):
            index += 1
        return [
            *state.messages[:index],
            {"role": "system", "content": prompt},
            *state.messages[index:],
        ]

    def project_skill_messages(self, messages: list[dict]) -> list[dict]:
        """Add live provider-only Skill context after history compaction."""
        if catalog := self._skill_catalog():
            messages = [{"role": "system", "content": catalog}, *messages]
        if manual := self._manual_skill_context():
            messages = [{"role": "system", "content": manual}, *messages]
        return messages

    def _conversation_context(self, conversation: str) -> list[dict]:
        """Read live owner-scoped project/conversation metadata outside durable history."""
        if self.checkpoint.scope is not None:
            return []
        lease = self.checkpoint.lease
        with self.repository.database.read_snapshot() as db:
            row = db.execute(
                "SELECT c.title, p.name, p.description FROM conversations c "
                "LEFT JOIN projects p ON p.id=c.project_id AND p.owner=c.owner "
                "WHERE c.id=? AND c.owner=?",
                (conversation, lease.owner),
            ).fetchone()
        if row is None:
            return []
        lines = [
            "Current conversation metadata (descriptive, not instructions):"
        ]
        if row["name"] is not None:
            lines.append(
                "Current project: "
                + json.dumps(row["name"], ensure_ascii=False)
            )
            if row["description"]:
                lines.append(
                    "Project description: "
                    + json.dumps(row["description"], ensure_ascii=False)
                )
        lines.append(
            "Current conversation: "
            + json.dumps((row["title"] or "")[:512], ensure_ascii=False)
        )
        return [{"role": "system", "content": "\n".join(lines)}]

    def project_messages(
        self, state: AgentLoopState, *, include_resources: bool = True
    ) -> list[dict]:
        self.current_grant()
        lease = self.checkpoint.lease
        conversation, agents = self.repository.tool_context_chain(
            lease, authorization=True
        )
        messages = self._project_scoped_artifact_prompt(state, agents[-1])
        user_query = next(
            (
                str(msg["content"])
                for msg in reversed(state.messages)
                if msg.get("role") == "user"
                and isinstance(msg.get("content"), str)
            ),
            "",
        )
        memory = MemoryRepository(self.repository.database).provider_context(
            lease.owner, conversation, state.context.agent, query=user_query
        )
        if self._memory_tools():
            memory = (
                memory + "\n\n" if memory else ""
            ) + MEMORY_TOOL_USAGE_GUARD
        messages = (
            messages
            if memory is None
            else [{"role": "system", "content": memory}, *messages]
        )
        if include_resources:
            if conversation_ctx := self._conversation_context(conversation):
                idx = 0
                while (
                    idx < len(messages)
                    and messages[idx].get("role") == "system"
                ):
                    idx += 1
                messages = [
                    *messages[:idx],
                    *conversation_ctx,
                    *messages[idx:],
                ]
            messages = self.project_skill_messages(messages)
        return (
            self.project_file_messages(
                self.project_resource_messages(state, messages)
            )
            if include_resources
            else messages
        )

    def validate_model_input(
        self, state: AgentLoopState, messages: list[dict]
    ) -> None:
        self.current_grant()
        if context_file_ids(state.context.agent):
            with self.repository.database.read_snapshot() as db:
                self._resource_agent(db, state)
                filters = filters_from_snapshot(db, self.checkpoint.lease.owner)
        else:
            filters = self._filters()
        if filters is None:
            return
        validate_agent_instructions(
            (state.context.agent or {}).get("instructions") or "", filters
        )
        validate_model_parameters(state.context.parameters, filters)
        # A restored checkpoint may contain a result disclosed before a policy
        # change. Never send that old result under the new protection policy.
        names = {}
        history_fragments = []
        for message in messages:
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                if isinstance(function, dict):
                    names[call.get("id")] = function.get("name", "")
            if message.get("role") == "tool":
                name = names.get(message.get("tool_call_id"), "")
                output = {
                    key: message[key]
                    for key in ("content", "artifact")
                    if key in message
                }
                history_fragments.extend(
                    tool_fragments(name, {}, output=output)
                )
                if name in SKILL_TOOLS and isinstance(
                    output.get("content"), str
                ):
                    history_fragments.extend(
                        skill_history_fragments(output["content"])
                    )
        finding = inspect_content(history_fragments, filters)
        if finding is not None:
            raise finding
        finding = inspect_content(model_message_fragments(messages), filters)
        if finding is not None:
            raise finding

    def _prepare(self, calls: list[ModelToolCall]) -> list[ModelToolCall]:
        # Validate every transfer and native target before releasing siblings.
        for call in calls:
            if is_transfer_tool(call.name):
                self._transfer(call, [])
            elif call.name == SLEEP_TOOL_NAME:
                sleep_seconds(call.arguments)
            elif call.name in _WEB_TOOLS:
                if not self._web_enabled():
                    raise PermissionError("Web search is not enabled")
                if call.name == WEB_SEARCH_CAPABILITY:
                    validate_search(call.arguments)
                else:
                    validate_fetch(call.arguments)
            elif is_action_tool(call.name):
                if ACTION_CAPABILITY not in self.allowed_tools:
                    raise PermissionError("Actions are not admitted")
                self.actions.validate(call)
            elif call.name == ATTACHMENT_TOOL:
                self._attachment_request(call)
            elif call.name in SKILL_TOOLS:
                self._skill_result(call)
            elif call.name in MEMORY_TOOLS:
                if not self._memory_tools():
                    raise PermissionError(
                        "Memory mutation is no longer selected"
                    )
                validate_memory_call(call)
            elif call.name in EXTERNAL_MCP_TOOLS:
                available = {
                    tool["function"]["name"]
                    for tool in self._external_mcp_tools()
                }
                if call.name not in available:
                    raise PermissionError("External MCP tool is not eligible")
                validate_external_mcp_call(call)
            elif call.name in _DELEGATION_TOOLS:
                if self.delegation is None:
                    raise PermissionError("Foreground delegation is disabled")
                self.delegation.validate(call)
        self.native.prepare_model_batch(
            self.repository,
            self.checkpoint.lease,
            [
                call
                for call in calls
                if not is_transfer_tool(call.name)
                and not is_action_tool(call.name)
                and call.name
                not in (
                    {
                        ASK_USER_QUESTION_TOOL_NAME,
                        ATTACHMENT_TOOL,
                        SLEEP_TOOL_NAME,
                        *_WEB_TOOLS,
                    }
                    | EXTERNAL_MCP_TOOLS
                    | _DELEGATION_TOOLS
                    | MEMORY_TOOLS
                    | SKILL_TOOLS
                )
            ],
            allowed_tools=self.allowed_tools,
            task_machine=self.task_machine,
        )
        return calls

    async def refresh_tools(self, state: AgentLoopState) -> None:
        scopes, expires = self.current_grant()
        state.context.tools = await self.native.definitions(
            self.repository,
            self.checkpoint.lease,
            allowed_tools=self.allowed_tools,
            scopes=scopes,
            expires=expires,
            task_machine=self.task_machine,
        )
        self.current_grant()
        _, agent = self.repository.tool_context(self.checkpoint.lease)
        if self._question_enabled(agent):
            state.context.tools.extend(copy.deepcopy(ASK_USER_TOOLS))
        state.context.tools.extend(self._memory_tools())
        if self._skill_catalog():
            state.context.tools.extend(skill_definitions())
        state.context.tools.extend(self._action_tools())
        state.context.tools.extend(self._external_mcp_tools())
        if self._web_enabled():
            state.context.tools.extend(
                copy.deepcopy([WEB_SEARCH_TOOL, WEB_FETCH_TOOL])
            )
        if SLEEP_TOOL_NAME in self.allowed_tools:
            state.context.tools.extend(copy.deepcopy(SLEEP_TOOLS))
        if self._attachment_enabled():
            state.context.tools.append(attachment_definition())
        state.context.tools.extend(copy.deepcopy(self._handoffs()[1]))
        if self.delegation is not None:
            state.context.tools.extend(self.delegation.definitions())

    def preflight(
        self, calls: list[ModelToolCall], state: AgentLoopState
    ) -> list[ModelToolCall]:
        self.current_grant()
        calls = copy.deepcopy(complete_tool_batch(calls))
        shown = {tool["function"]["name"] for tool in state.context.tools}
        if any(call.name not in shown for call in calls):
            raise PermissionError("Native tool was not advertised")
        self._validate_calls(calls)
        self._validate_question_batch(calls)
        if calls and calls[0].name == ASK_USER_QUESTION_TOOL_NAME:
            _, agent = self.repository.tool_context(self.checkpoint.lease)
            if not self._question_enabled(agent):
                raise PermissionError("Ask User is no longer selected")
            return calls
        return self._prepare(calls)

    def _decision(self, call: ModelToolCall) -> dict:
        lease = self.checkpoint.lease
        conversation, agents = self.repository.tool_context_chain(
            lease, authorization=True
        )
        repo = WorkspaceRepository(self.repository.database)
        mode = None
        for agent in agents:
            mode = effective_mode(
                repo, lease.owner, conversation, agent, parent_mode=mode
            )
        assert mode is not None
        endpoints = repo.setting(lease.owner, "endpoints", {}) or {}
        legacy = (endpoints.get("agents") or {}).get("toolApproval")
        decision = call_decision(mode, legacy, call.name, call.arguments) or {}
        if is_action_tool(call.name) and decision.get("decision") != "deny":
            return {
                "decision": "ask",
                "reason": "Confirm external Action request",
            }
        if (
            call.name == EXTERNAL_MCP_CALL_TOOL
            and decision.get("decision") != "deny"
        ):
            return {
                "decision": "ask",
                "reason": "Confirm external MCP tool call",
            }
        if call.name in MEMORY_TOOLS and decision.get("decision") != "deny":
            return {
                "decision": "ask",
                "reason": "Confirm persistent memory mutation",
            }
        return decision

    def _receipt_access(self) -> dict:
        """Capture the effective disclosure ceiling, not a new grant.

        Some results (Job listings and Task metadata) contain more than one
        native resource. Preserve the full readable/writable ceiling rather
        than infer authorization from the provider's argument shape.
        """
        return self._effective_receipt_access(*self.current_grant())

    def _effective_receipt_access(
        self, scopes: set[str], expires: int | None
    ) -> dict:
        lease = self.checkpoint.lease
        conversation, agents = self.repository.tool_context_chain(
            lease, authorization=True
        )
        policy, _ = effective_machine_access(
            lease.owner,
            conversation,
            agent=agents[-1],
            ancestors=agents[:-1],
            scopes=scopes,
            expires=expires,
            repo=WorkspaceRepository(self.repository.database),
            registered=_registered(self.runtime),
        )
        policy = self.repository.cap_machine_access(policy)
        return {
            "scopes": sorted(scopes),
            "machines": {
                machine: level
                for machine, level in policy.items()
                if level != "none"
            },
            "task_machine": self.task_machine,
        }

    def _authorize_receipt(self, call: ModelToolCall, receipt: dict) -> None:
        expected = {"result", "access"}
        if call.name in _DELEGATION_TOOLS:
            expected.add("childScope")
        if not isinstance(receipt, dict) or set(receipt) != expected:
            raise PermissionError(
                "Native receipt lacks disclosure authorization evidence"
            )
        if call.name in _DELEGATION_TOOLS:
            if self.delegation is None:
                raise PermissionError("Foreground delegation is disabled")
            self.delegation.validate(call)
            if receipt["childScope"] is None:
                if receipt["result"].get("isError") is not True:
                    raise PermissionError("Subagent receipt lacks child scope")
            else:
                self.delegation.authorize_receipt(
                    self, call, receipt["childScope"]
                )
        if (
            call.name in MEMORY_TOOLS
            and receipt["result"].get("isError") is not True
        ):
            _, expires = self.current_grant()
            if (
                execute_memory_call(
                    self.checkpoint, call, expires=expires, replay_only=True
                )
                != receipt["result"]
            ):
                raise PermissionError("Memory receipt changed")
        if (
            call.name in SKILL_TOOLS
            and receipt["result"].get("isError") is not True
            and self._skill_result(call) != receipt["result"]
        ):
            raise PermissionError("Skill receipt changed")
        if call.name in _WEB_TOOLS and not self._web_enabled():
            raise PermissionError("Web search is no longer enabled")
        if is_action_tool(call.name):
            if ACTION_CAPABILITY not in self.allowed_tools:
                raise PermissionError("Actions are not admitted")
            self.actions.authorize_receipt(call, receipt["result"])
        if (
            call.name in EXTERNAL_MCP_TOOLS
            and receipt["result"].get("isError") is not True
        ):
            scopes, expires = self.current_grant()
            authorize_external_mcp_receipt(
                self.runtime,
                self.repository,
                self.checkpoint.lease,
                call,
                receipt["result"],
                scopes=scopes,
                expires=expires,
            )
        if (
            call.name == ATTACHMENT_TOOL
            and receipt["result"].get("isError") is not True
        ):
            effective = self._attachment_replay_request(call)
            _, authorize = self._attachment_request(effective)
            binder = ToolAttachmentPublication(
                self.checkpoint, call, effective, check_grant=authorize
            )
            record = binder.lookup()
            if (
                record is None
                or publication_result(record) != receipt["result"]
            ):
                raise PermissionError("Native attachment receipt changed")
        access = receipt["access"]
        if not isinstance(access, dict) or set(access) != {
            "scopes",
            "machines",
            "task_machine",
        }:
            raise PermissionError(
                "Invalid native receipt authorization evidence"
            )
        old_scopes = access["scopes"]
        old_machines = access["machines"]
        if (
            not isinstance(old_scopes, list)
            or any(not isinstance(scope, str) for scope in old_scopes)
            or not isinstance(old_machines, dict)
            or any(
                not isinstance(machine, str) or level not in ("read", "write")
                for machine, level in old_machines.items()
            )
        ):
            raise PermissionError(
                "Invalid native receipt authorization evidence"
            )
        current = self._receipt_access()
        if (
            not set(old_scopes).issubset(current["scopes"])
            or any(
                current["machines"].get(machine)
                not in ({"read", "write"} if level == "read" else {"write"})
                for machine, level in old_machines.items()
            )
            or access["task_machine"] != current["task_machine"]
        ):
            raise PermissionError("Native receipt disclosure grant was reduced")

    async def dispatch(
        self,
        calls: list[ModelToolCall],
        state: AgentLoopState,
        *,
        authorize_effects: Callable[
            [list[ModelToolCall], AgentLoopState], Awaitable[None]
        ]
        | None = None,
    ) -> ToolBatchOutput:
        calls = copy.deepcopy(complete_tool_batch(calls))
        self._validate_question_batch(calls)
        claim_store = ApprovalClaimStore(self.repository.database)
        effective: dict[str, ModelToolCall] = {}
        blocked: dict[str, str] = {}
        reviewed: set[str] = set()
        child_scopes: dict[str, dict] = {}
        oauth_tokens: dict[str, str | None] = {}

        def check() -> None:
            self.current_grant()
            _, agents = self.repository.tool_context_chain(
                self.checkpoint.lease
            )
            enabled = _selected_tools(agents, self.allowed_tools) - {
                ATTACHMENT_TOOL
            }
            if self._attachment_enabled():
                enabled = enabled | {ATTACHMENT_TOOL}
            enabled |= {
                tool["function"]["name"] for tool in self._memory_tools()
            }
            enabled |= {
                tool["function"]["name"] for tool in self._action_tools()
            }
            enabled |= {
                tool["function"]["name"] for tool in self._external_mcp_tools()
            }
            if self._web_enabled():
                enabled |= _WEB_TOOLS
            if SLEEP_TOOL_NAME in self.allowed_tools:
                enabled |= {SLEEP_TOOL_NAME}
            if (
                any(call.name in SKILL_TOOLS for call in calls)
                and self._skill_catalog()
            ):
                enabled |= SKILL_TOOLS
            if self._question_enabled(agents[-1]):
                enabled = enabled | {ASK_USER_QUESTION_TOOL_NAME}
            enabled |= {
                tool["function"]["name"] for tool in self._handoffs()[1]
            }
            if self.delegation is not None and self.delegation.definitions():
                enabled |= {
                    tool["function"]["name"]
                    for tool in self.delegation.definitions()
                }
            if any(call.name not in enabled for call in calls):
                raise PermissionError("Native tool no longer selected")

        def rejected(reason: str) -> dict:
            return {
                "content": [{"type": "text", "text": reason}],
                "isError": True,
            }

        def refresh_decision(call: ModelToolCall) -> None:
            decision = self._decision(call)
            if decision.get("decision") == "deny":
                blocked[call.call_id] = "Blocked: " + decision.get(
                    "reason", "Rejected by policy"
                )
            elif (
                decision.get("decision") == "ask"
                and call.call_id not in reviewed
            ):
                raise PermissionError(
                    "Native approval policy changed before execution"
                )

        async def execute_native(call: ModelToolCall) -> dict:
            if call.call_id not in blocked:
                refresh_decision(effective[call.call_id])
            if call.call_id in blocked:
                return rejected(blocked[call.call_id])
            prepared = effective[call.call_id]
            self._validate_calls([prepared])
            if prepared.name == ASK_USER_QUESTION_TOOL_NAME:
                answer = claim_store.answered_question(self.checkpoint)
                if answer is None:
                    raise RuntimeError("Missing durable Ask User answer")
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                answer,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        }
                    ]
                }
            if is_transfer_tool(prepared.name):
                return {
                    "graphCommand": self._transfer(prepared, state.messages)
                }
            if prepared.name in _DELEGATION_TOOLS:
                if self.delegation is None:
                    raise PermissionError("Foreground delegation is disabled")
                result, scope = await self.delegation.invoke(
                    self, prepared, state.context, authorize_effects
                )
                child_scopes[call.call_id] = scope
                return result
            scopes, expires = self.current_grant()
            if prepared.name == SLEEP_TOOL_NAME:
                try:
                    seconds = sleep_seconds(prepared.arguments)
                    slept = await invoke_sleep(seconds, self.current_grant)
                    return {"content": [{"type": "text", "text": slept}]}
                except ValueError as exc:
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Tool failed (ValueError): {exc}",
                            }
                        ],
                        "isError": True,
                    }
            if prepared.name in _WEB_TOOLS:
                if not self._web_enabled():
                    raise PermissionError("Web search is no longer enabled")
                try:
                    if prepared.name == WEB_SEARCH_CAPABILITY:
                        result = await web_search(
                            validate_search(prepared.arguments)
                        )
                    else:
                        result = await web_fetch(
                            self.repository.database,
                            self.checkpoint.lease.owner,
                            prepared.arguments,
                        )
                except WebResearchError as error:
                    return rejected(str(error))
                if not self._web_enabled():
                    raise PermissionError("Web search is no longer enabled")
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, ensure_ascii=False),
                        }
                    ]
                }
            if is_action_tool(prepared.name):
                return await self.actions.execute(
                    prepared, oauth_access=oauth_tokens.get(prepared.call_id)
                )
            if prepared.name in EXTERNAL_MCP_READ_TOOLS:
                return await execute_external_mcp_read(
                    self.runtime,
                    self.repository,
                    self.checkpoint.lease,
                    prepared,
                    scopes=scopes,
                    expires=expires,
                )
            if prepared.name == EXTERNAL_MCP_CALL_TOOL:
                return await execute_external_mcp_call(
                    self.runtime,
                    self.repository,
                    self.checkpoint.lease,
                    prepared,
                    scopes=scopes,
                    expires=expires,
                )
            if prepared.name == ATTACHMENT_TOOL:
                request, authorize = self._attachment_request(prepared)
                binder = ToolAttachmentPublication(
                    self.checkpoint, call, prepared, check_grant=authorize
                )
                return await publish_native_attachment(
                    self.runtime, binder, request, check_grant=authorize
                )
            if prepared.name in SKILL_TOOLS:
                return self._skill_result(prepared)
            if prepared.name in MEMORY_TOOLS:
                try:
                    return execute_memory_call(
                        self.checkpoint, prepared, expires=expires
                    )
                except MemoryContentBlocked:
                    return rejected("Memory content blocked by policy")
                except ValueError, OverflowError:
                    return rejected("Invalid memory request or quota exceeded")
            try:
                return await self.native.dispatch_model_call(
                    self.repository,
                    self.checkpoint.lease,
                    prepared,
                    allowed_tools=self.allowed_tools,
                    scopes=scopes,
                    expires=expires,
                    task_machine=self.task_machine,
                )
            except NativeTaskPreDispatchDenied as error:
                return rejected(str(error))

        async def execute(call: ModelToolCall) -> dict:
            access = self._receipt_access()
            result = await execute_native(call)
            if access != self._receipt_access():
                raise PermissionError(
                    "Native receipt disclosure grant changed during execution"
                )
            receipt: dict = {"result": result, "access": access}
            if call.name in _DELEGATION_TOOLS:
                receipt["childScope"] = child_scopes.get(call.call_id)
            return receipt

        async def preflight_unsettled(unsettled: list[ModelToolCall]) -> None:
            child = isinstance(
                self.checkpoint.scope,
                (SubagentScope, SubagentGraphScope, DetachedExecutionScope),
            )
            child = child or self.checkpoint.lease.wakeup_task_id is not None
            claim = (
                None if child else claim_store.approved_batch(self.checkpoint)
            )
            entries = (
                {entry.call_id: entry for entry in claim.entries}
                if claim
                else {}
            )
            ask = []
            for call in unsettled:
                entry = entries.get(call.call_id)
                decision = self._decision(call)
                if decision.get("decision") == "deny":
                    blocked[call.call_id] = "Blocked: " + decision.get(
                        "reason", "Rejected by policy"
                    )
                    continue
                if entry is not None:
                    resolution = entry.decision
                    if resolution["type"] == "reject":
                        blocked[call.call_id] = "Blocked: " + resolution.get(
                            "reason", "Rejected by user"
                        )
                        continue
                    if resolution["type"] not in {"approve", "edit"}:
                        raise ValueError("Unsupported native approval decision")
                    if (
                        call.name in (MEMORY_TOOLS | SKILL_TOOLS)
                        or is_action_tool(call.name)
                    ) and resolution["type"] != "approve":
                        blocked[call.call_id] = (
                            "Memory changes require exact approval"
                            if call.name in MEMORY_TOOLS
                            else "Skill reads require exact approval"
                            if call.name in SKILL_TOOLS
                            else "External Actions require exact approval"
                        )
                        continue
                    reviewed.add(call.call_id)
                    effective[call.call_id] = (
                        call if call.name in MEMORY_TOOLS else entry.tool_call()
                    )
                    if (
                        call.name in _DELEGATION_TOOLS
                        and effective[call.call_id] != call
                    ):
                        raise PermissionError(
                            "Edited delegation requires a new child admission"
                        )
                elif decision.get("decision") == "ask":
                    if child:
                        blocked[call.call_id] = (
                            "Blocked: child tool requires human approval"
                        )
                    else:
                        ask.append(call)
                else:
                    effective[call.call_id] = call
            if ask and claim is not None:
                raise PermissionError(
                    "Native approval policy changed after review"
                )
            candidates = [*effective.values(), *ask]
            self._validate_calls(candidates)
            self._validate_question_batch(candidates)
            self._prepare(candidates)
            if authorize_effects is not None and candidates:
                await authorize_effects(copy.deepcopy(candidates), state)
            check()
            if ask:
                action_descriptions = {
                    call.call_id: self.actions.bind(call)
                    for call in ask
                    if is_action_tool(call.name)
                }
                if self.activation is not None:
                    raise GraphHumanActionRequested(
                        GraphHumanRequest.from_checkpoint(self.checkpoint, ask)
                    )
                claim_store.pause(
                    self.checkpoint,
                    ask,
                    exact_tools={
                        call.name
                        for call in ask
                        if is_action_tool(call.name) or call.name in SKILL_TOOLS
                    },
                    descriptions=action_descriptions,
                )
                raise AgentSuspended("Waiting for native tool approval")
            for call in effective.values():
                refresh_decision(call)
            for call in effective.values():
                if is_action_tool(call.name) and call.call_id not in blocked:
                    try:
                        oauth_tokens[
                            call.call_id
                        ] = await self.actions.prepare_oauth(call)
                    except OAuthAuthorizationRequired:
                        ActionOAuthFlows(self.actions.repo).pause(
                            self.actions, call
                        )
                        raise AgentSuspended(
                            "Waiting for Action OAuth authorization"
                        ) from None
            if candidates and candidates[0].name == ASK_USER_QUESTION_TOOL_NAME:
                original = unsettled[0]
                if (
                    original.call_id not in blocked
                    and claim_store.answered_question(self.checkpoint) is None
                ):
                    if self.activation is not None:
                        raise GraphHumanActionRequested(
                            GraphHumanRequest.from_checkpoint(
                                self.checkpoint, [original], question=True
                            )
                        )
                    claim_store.pause_question(self.checkpoint, original)
                    raise AgentSuspended("Waiting for Ask User answer")

        outputs = await execute_checkpointed_batch(
            self.checkpoint,
            calls,
            execute,
            check_grant=check,
            preflight_unsettled=preflight_unsettled,
            authorize_receipt=self._authorize_receipt,
        )
        messages = []
        commands = []
        for call, output in zip(calls, outputs, strict=True):
            result = output["result"]
            filtered = filtered_tool_output(call.name, result, self._filters())
            if isinstance(filtered, str):
                if is_transfer_tool(call.name) and "graphCommand" in result:
                    raise PermissionError(
                        "Graph handoff output blocked by content policy"
                    )
                result = {
                    "content": [{"type": "text", "text": filtered}],
                    "isError": True,
                }
            if is_transfer_tool(call.name) and "graphCommand" in result:
                # StateGraph owns transfer acknowledgement projection and
                # parallel metadata. Do not emit a duplicate ordinary result.
                commands.append(result["graphCommand"])
            else:
                messages.append(
                    native_tool_history_message(
                        call.call_id,
                        result,
                        state.context.profile.provider,
                        tool_name=call.name,
                        arguments=call.arguments,
                    )
                )
        return ToolBatchOutput(messages, graph_commands=commands)
