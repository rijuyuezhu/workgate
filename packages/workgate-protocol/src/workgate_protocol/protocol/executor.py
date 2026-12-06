"""Executor protocol v1 wire models."""

from enum import StrEnum
from ipaddress import IPv4Address, IPv4Network
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    field_validator,
    model_validator,
)

from .endpoint_migration import (
    EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION as EXECUTOR_CAPABILITY_ENDPOINT_MIGRATION,
)
from .endpoint_migration import (
    EXECUTOR_ENDPOINT_PROOF_PATH as EXECUTOR_ENDPOINT_PROOF_PATH,
)
from .endpoint_migration import (
    ExecutorEndpointMigrationOffer as ExecutorEndpointMigrationOffer,
)
from .endpoint_migration import (
    ExecutorEndpointProofRequest as ExecutorEndpointProofRequest,
)
from .endpoint_migration import (
    ExecutorEndpointProofResponse as ExecutorEndpointProofResponse,
)
from .ids import CommandId, ReservedJobId, ReservedShellId, SessionId

EXECUTOR_PAIR_START_PATH = "/executor/v1/pair/start"
EXECUTOR_PAIR_POLL_PATH = "/executor/v1/pair/poll"
EXECUTOR_HELLO_PATH = "/executor/v1/hello"
EXECUTOR_VALIDATE_PATH = "/executor/v1/validate"
EXECUTOR_HEARTBEAT_PATH = "/executor/v1/heartbeat"
EXECUTOR_POLL_PATH = "/executor/v1/poll"
EXECUTOR_RESULT_PATH = "/executor/v1/result"
EXECUTOR_TRANSFER_PREFIX = "/executor/v1/transfer"
EXECUTOR_TRANSFER_TOKEN_HEADER = "x-workgate-transfer-token"
EXECUTOR_CAPABILITY_SESSIONS = "sessions.v1"
EXECUTOR_CAPABILITY_BROWSER = "browser.v1"
EXECUTOR_CAPABILITY_GUI = "gui.v1"

SESSION_CREATE_OP = "session.create"
SESSION_LOOKUP_OP = "session.lookup"
SESSION_TERMINATE_OP = "session.terminate"
SESSION_CHANGE_WORKDIR_OP = "session.change_workdir"
JOB_START_RESERVED_OP = "job.start_reserved"
JOB_RETRY_RESERVED_OP = "job.retry_reserved"
JOB_LOOKUP_ATTEMPT_OP = "job.lookup_attempt"
JOB_LIST_ATTEMPTS_OP = "job.list_attempts"
JOB_CANCEL_ATTEMPT_OP = "job.cancel_attempt"
SHELL_START_RESERVED_OP = "shell.start_reserved"
SHELL_LOOKUP_RESERVED_OP = "shell.lookup_reserved"


class ReservedExecutionRequest(BaseModel):
    """Shared private execution arguments for reserved native resources."""

    model_config = ConfigDict(extra="forbid", strict=True)
    tool: Literal["bash", "run_python_code"]
    command: str | None = None
    code: str | None = None
    cwd: str = "."
    timeout_s: int | None = None
    max_output_bytes: int | None = None
    env: dict[str, str] | None = None

    @model_validator(mode="after")
    def validate_command(self) -> Self:
        if self.tool == "bash":
            if self.command is None or self.code is not None:
                raise ValueError(
                    "Reserved Bash execution requires command only"
                )
        elif self.code is None or self.command is not None:
            raise ValueError("Reserved Python execution requires code only")
        return self


class ReservedJobStartRequest(ReservedExecutionRequest):
    """Internal tracked Bash/Python request; not a public tool argument."""

    job_id: ReservedJobId
    async_: bool = False
    persist_on_timeout: bool = False
    name: str | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        if not (self.async_ or self.persist_on_timeout):
            raise ValueError("Reserved Job creation requires tracked execution")
        return self


class ReservedJobAttemptRequest(BaseModel):
    """Exact native attempt, not merely the reusable public Job ID."""

    model_config = ConfigDict(extra="forbid", strict=True)
    job_id: ReservedJobId
    attempt: int = Field(ge=1)
    retry_key: CommandId | None = None

    @model_validator(mode="after")
    def validate_retry_key(self) -> Self:
        if (self.attempt == 1) != (self.retry_key is None):
            raise ValueError(
                "Retry key is required for attempts after the first"
            )
        return self


class ReservedJobLookupRequest(ReservedJobAttemptRequest):
    """Exact attempt lookup with a bounded native log tail."""

    lines: int = Field(default=200, ge=1, le=5000)


class ReservedJobAttemptBatchRequest(BaseModel):
    """Bounded private metadata lookup, with no Job log reads."""

    model_config = ConfigDict(extra="forbid", strict=True)
    attempts: list[ReservedJobAttemptRequest] = Field(
        min_length=1, max_length=64
    )

    @model_validator(mode="after")
    def distinct_jobs(self) -> Self:
        if len({attempt.job_id for attempt in self.attempts}) != len(
            self.attempts
        ):
            raise ValueError("Duplicate Job metadata target")
        return self


class ReservedShellStartRequest(ReservedExecutionRequest):
    """Internal PTY request with the exact private native Shell handle."""

    shell_id: ReservedShellId


class ReservedShellLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shell_id: ReservedShellId


class ReservedShellLookupResult(ReservedShellLookupRequest):
    session_id: SessionId
    present: bool


class ExecutorRuntimeOwnership(StrEnum):
    """Who owns replacement authority for this executor runtime."""

    CONTROL_MANAGED = "control-managed"
    SELF_CONTAINED = "self-contained"
    EXTERNAL_PACKAGE = "external-package"
    SOURCE = "source"
    UNKNOWN = "unknown"


class ExecutorRuntimeSummary(BaseModel):
    """Bounded runtime/build metadata reported during hello."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workgate_version: str = Field(min_length=1, max_length=128)
    build: str | None = Field(default=None, min_length=1, max_length=128)
    platform: str | None = Field(default=None, min_length=1, max_length=128)
    ownership: ExecutorRuntimeOwnership = ExecutorRuntimeOwnership.UNKNOWN


class SessionInventorySummary(BaseModel):
    """Thin authoritative session row in the complete hello inventory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: SessionId
    workdir: str = Field(min_length=1, max_length=4096)
    last_active_at: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    has_persistent_shells: bool = False
    has_active_jobs: bool = False


class ShellInventorySummary(BaseModel):
    """Thin persistent-shell ownership row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    shell_id: str = Field(min_length=1, max_length=128)
    session_id: SessionId


class JobInventorySummary(BaseModel):
    """Thin background-job ownership/status row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(min_length=1, max_length=128)
    session_id: SessionId
    status: str = Field(min_length=1, max_length=64)
    # Local-only cutover evidence; not part of the Hello wire schema.
    _shell_absence_confirmed: bool = PrivateAttr(default=False)


class TrustedOverlay(BaseModel):
    """Advisory, executor-reported overlay membership (not an authorization)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["tailscale"]
    tailnet_id: str = Field(min_length=1, max_length=128)
    ipv4: str = Field(min_length=7, max_length=15)

    @field_validator("ipv4")
    @classmethod
    def only_tailnet_ipv4(cls, address: str) -> str:
        try:
            ip = IPv4Address(address)
        except ValueError as exc:
            raise ValueError("overlay IPv4 address is invalid") from exc
        if ip not in IPv4Network("100.64.0.0/10"):
            raise ValueError("overlay IPv4 address is not Tailscale CGNAT")
        return str(ip)


class ExecutorHelloRequest(BaseModel):
    """Authenticated reconnect hello with a complete bounded inventory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runtime: ExecutorRuntimeSummary
    capabilities: tuple[str, ...] = ()
    overlay: TrustedOverlay | None = None
    boot_id: str | None = Field(default=None, min_length=1, max_length=256)
    default_workdir: str = Field(min_length=1, max_length=4096)
    sessions: tuple[SessionInventorySummary, ...]
    shells: tuple[ShellInventorySummary, ...]
    jobs: tuple[JobInventorySummary, ...]
    connected_control_url: str | None = Field(
        default=None, min_length=1, max_length=512
    )
    endpoint_migration_ready: bool = False


class ExecutorHelloResponse(BaseModel):
    """Control timing policy returned after a successful authenticated hello."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    heartbeat_interval_s: int = Field(gt=0)
    offline_after_s: int = Field(gt=0)
    poll_timeout_s: int = Field(gt=0)
    required_workgate_version: str = Field(min_length=1, max_length=128)
    runtime_update_required: bool
    endpoint_migration: ExecutorEndpointMigrationOffer | None = None

    @model_validator(mode="after")
    def _offline_threshold_exceeds_heartbeat(self) -> ExecutorHelloResponse:
        if self.offline_after_s <= self.heartbeat_interval_s:
            raise ValueError("offline_after_s must exceed heartbeat_interval_s")
        return self


class ExecutorHeartbeatResponse(BaseModel):
    """Hint to re-hello when Control's runtime or process-local state changes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    required_workgate_version: str = Field(min_length=1, max_length=128)


class ExecutorHeartbeatRequest(BaseModel):
    """Empty authenticated presence request; reply 204 or re-hello hint 200."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExecutorPollRequest(BaseModel):
    """Empty authenticated long-poll request for at most one command."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExecutorCommand(BaseModel):
    """One ordinary executor operation offered exactly once by control."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: CommandId
    op: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[a-z][a-z0-9_.-]*$",
    )
    session_id: SessionId | None = None
    args: dict[str, JsonValue] = Field(default_factory=dict)


class OperationError(BaseModel):
    """Feature-owned operation failure returned inside an executor result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[a-z][a-z0-9_.-]*$",
    )
    message: str = Field(min_length=1, max_length=1000)
    data: dict[str, JsonValue] | None = None


class ExecutorResult(BaseModel):
    """One success or feature-specific failure for the same live command id."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: CommandId
    ok: bool
    result: JsonValue = None
    error: OperationError | None = None

    @model_validator(mode="after")
    def _match_result_shape(self) -> ExecutorResult:
        if self.ok and self.error is not None:
            raise ValueError(
                "successful executor result must not include error"
            )
        if not self.ok and self.error is None:
            raise ValueError("failed executor result must include error")
        if not self.ok and self.result is not None:
            raise ValueError("failed executor result must not include result")
        return self
