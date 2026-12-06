import ast
import base64
import re
from importlib.util import resolve_name
from pathlib import Path

import pytest
from pydantic import ValidationError

from workgate_core.version import __version__
from workgate_protocol.protocol.credentials import (
    executor_credential_is_trusted,
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.errors import (
    ProtocolError,
    ProtocolErrorCode,
    ProtocolErrorResponse,
)
from workgate_protocol.protocol.executor import (
    EXECUTOR_HEARTBEAT_PATH,
    EXECUTOR_HELLO_PATH,
    EXECUTOR_PAIR_POLL_PATH,
    EXECUTOR_PAIR_START_PATH,
    EXECUTOR_POLL_PATH,
    EXECUTOR_RESULT_PATH,
    EXECUTOR_VALIDATE_PATH,
    ExecutorCommand,
    ExecutorHelloRequest,
    ExecutorHelloResponse,
    ExecutorResult,
    ExecutorRuntimeSummary,
    JobInventorySummary,
    OperationError,
    ReservedExecutionRequest,
    ReservedJobAttemptRequest,
    SessionInventorySummary,
    ShellInventorySummary,
)
from workgate_protocol.protocol.ids import (
    new_command_id,
    new_device_code,
    new_executor_id,
    new_reserved_job_id,
    new_session_id,
    new_user_code,
)
from workgate_protocol.protocol.pairing import (
    PairApprovalRequest,
    PairDecision,
    PairingExecutorMetadata,
    PairPollRequest,
    PairPollSuccess,
    PairStartRequest,
    PairStartResponse,
)
from workgate_protocol.schemas.result_models.jobs import (
    JobInfo,
    JobStopOutput,
    ReservedJobAttemptReceipt,
    ReservedJobCancelReceipt,
)


def _decoded_token_bytes(value: str, prefix: str) -> bytes:
    encoded = value.removeprefix(prefix)
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def test_executor_protocol_v1_paths_are_frozen_under_executor_namespace() -> (
    None
):
    assert {
        EXECUTOR_PAIR_START_PATH,
        EXECUTOR_PAIR_POLL_PATH,
        EXECUTOR_HELLO_PATH,
        EXECUTOR_VALIDATE_PATH,
        EXECUTOR_HEARTBEAT_PATH,
        EXECUTOR_POLL_PATH,
        EXECUTOR_RESULT_PATH,
    } == {
        "/executor/v1/pair/start",
        "/executor/v1/pair/poll",
        "/executor/v1/hello",
        "/executor/v1/validate",
        "/executor/v1/heartbeat",
        "/executor/v1/poll",
        "/executor/v1/result",
    }


def test_protocol_ids_are_url_safe_and_have_required_randomness() -> None:
    executor_id = new_executor_id()
    session_id = new_session_id()
    command_id = new_command_id()
    device_code = new_device_code()

    assert len(_decoded_token_bytes(executor_id, "exec_")) == 16
    assert len(_decoded_token_bytes(session_id, "sess_")) == 16
    assert len(_decoded_token_bytes(command_id, "cmd_")) == 16
    assert len(_decoded_token_bytes(device_code, "pair_")) == 32
    for value in (executor_id, session_id, command_id, device_code):
        assert re.fullmatch(r"[A-Za-z0-9_-]+", value)


def test_pairing_user_code_avoids_ambiguous_glyphs() -> None:
    for _ in range(32):
        code = new_user_code()
        assert re.fullmatch(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", code)
        assert not ({"I", "O", "0", "1"} & set(code))


def test_executor_credential_uses_verifier_and_has_no_inactivity_expiry() -> (
    None
):
    credential = new_executor_credential()
    assert len(_decoded_token_bytes(credential, "wg_exec_")) == 32
    verifier = executor_credential_verifier(credential)

    # Trust has no `now` or `last_seen_at` input: seven days, thirty days, or
    # months offline cannot expire a credential by themselves.
    assert executor_credential_is_trusted(credential, verifier, revoked_at=None)
    assert not executor_credential_is_trusted(
        credential, verifier, revoked_at=2_000.0
    )
    assert not executor_credential_is_trusted(
        new_executor_credential(), verifier, revoked_at=None
    )
    assert not executor_credential_is_trusted(
        credential, "not-a-verifier", revoked_at=None
    )


def test_pairing_models_keep_human_code_separate_from_device_secret() -> None:
    executor_id = new_executor_id()
    device_code = new_device_code()
    user_code = new_user_code()
    credential = new_executor_credential()

    start = PairStartRequest(
        requested_name="desk",
        existing_executor_id=executor_id,
        metadata=PairingExecutorMetadata(
            hostname="desk.local", platform="linux", build="5.0.0a1"
        ),
    )
    response = PairStartResponse(
        device_code=device_code,
        user_code=user_code,
        verification_uri="https://workgate.example.com/pair",
        expires_in=600,
        poll_interval=5,
    )
    approval = PairApprovalRequest(
        user_code=user_code,
        decision=PairDecision.APPROVE,
        replace_executor_id=executor_id,
    )
    poll = PairPollRequest(device_code=device_code)
    success = PairPollSuccess(executor_id=executor_id, credential=credential)

    assert start.existing_executor_id == executor_id
    assert response.device_code == poll.device_code
    assert approval.user_code == response.user_code
    assert success.executor_id == executor_id
    assert success.credential == credential


def test_protocol_rejects_old_short_session_identity() -> None:
    with pytest.raises(ValidationError):
        ExecutorCommand(
            id=new_command_id(), op="shell.run", session_id="SESSION1"
        )


def test_hello_uses_complete_thin_resource_inventory() -> None:
    session_id = new_session_id()
    hello = ExecutorHelloRequest(
        runtime=ExecutorRuntimeSummary(
            workgate_version="5.0.0a1", platform="linux-x86_64"
        ),
        capabilities=("session", "shell"),
        default_workdir="/workspace",
        sessions=(
            SessionInventorySummary(
                session_id=session_id,
                workdir="/workspace/project",
                last_active_at=123.0,
                has_persistent_shells=True,
                has_active_jobs=True,
            ),
        ),
        shells=(
            ShellInventorySummary(shell_id="shell-1", session_id=session_id),
        ),
        jobs=(
            JobInventorySummary(
                job_id="job-1", session_id=session_id, status="running"
            ),
        ),
    )

    encoded = hello.model_dump(mode="json")
    assert encoded["sessions"] == [
        {
            "session_id": session_id,
            "workdir": "/workspace/project",
            "last_active_at": 123.0,
            "has_persistent_shells": True,
            "has_active_jobs": True,
        }
    ]
    assert encoded["shells"] == [
        {"shell_id": "shell-1", "session_id": session_id}
    ]
    assert encoded["jobs"] == [
        {
            "job_id": "job-1",
            "session_id": session_id,
            "status": "running",
        }
    ]
    assert "executor_id" not in encoded


def test_hello_requires_all_authoritative_inventory_fields() -> None:
    payload = {
        "runtime": {"workgate_version": "5.0.0a1"},
        "default_workdir": "/workspace",
        "sessions": [],
        "shells": [],
        "jobs": [],
    }

    hello = ExecutorHelloRequest.model_validate(payload)
    assert hello.sessions == ()
    assert hello.shells == ()
    assert hello.jobs == ()

    for missing in ("default_workdir", "sessions", "shells", "jobs"):
        with pytest.raises(ValidationError):
            ExecutorHelloRequest.model_validate(
                {key: value for key, value in payload.items() if key != missing}
            )


def test_hello_timing_requires_offline_threshold_after_heartbeat() -> None:
    ExecutorHelloResponse(
        heartbeat_interval_s=15,
        offline_after_s=60,
        poll_timeout_s=30,
        required_workgate_version=__version__,
        runtime_update_required=False,
    )

    with pytest.raises(ValidationError):
        ExecutorHelloResponse(
            heartbeat_interval_s=30,
            offline_after_s=30,
            poll_timeout_s=30,
            required_workgate_version=__version__,
            runtime_update_required=False,
        )


def test_command_envelope_is_minimal_and_executor_identity_is_not_in_body() -> (
    None
):
    command = ExecutorCommand(
        id=new_command_id(),
        op="file.write",
        session_id=new_session_id(),
        args={"path": "note.txt", "content": "hello"},
    )
    encoded = command.model_dump(mode="json")

    assert set(encoded) == {"id", "op", "session_id", "args"}
    with pytest.raises(ValidationError):
        ExecutorCommand.model_validate(
            {**encoded, "executor_id": new_executor_id()}
        )


def test_operation_and_protocol_errors_remain_separate() -> None:
    command_id = new_command_id()
    success = ExecutorResult(id=command_id, ok=True, result={"stdout": "ok"})
    failure = ExecutorResult(
        id=command_id,
        ok=False,
        error=OperationError(
            code="file_not_found",
            message="file does not exist",
        ),
    )
    unknown = ProtocolErrorResponse(
        error=ProtocolError(
            code=ProtocolErrorCode.UNKNOWN_COMMAND,
            message="command is no longer pending",
        )
    )

    assert success.error is None
    assert failure.result is None
    assert failure.error is not None
    assert failure.error.code == "file_not_found"
    assert unknown.error.code is ProtocolErrorCode.UNKNOWN_COMMAND

    with pytest.raises(ValidationError):
        ProtocolErrorResponse.model_validate(
            {"error": {"code": "file_not_found", "message": "missing"}}
        )

    with pytest.raises(ValidationError):
        ExecutorResult(id=command_id, ok=False)
    with pytest.raises(ValidationError):
        ExecutorResult(
            id=command_id,
            ok=True,
            error=OperationError(
                code="command_failed",
                message="command failed",
            ),
        )

    with pytest.raises(ValidationError, match="must not include result"):
        ExecutorResult(
            id=command_id,
            ok=False,
            result={"unexpected": True},
            error=OperationError(code="command_failed", message="failed"),
        )


@pytest.mark.parametrize(
    "kwargs", [{}, {"code": "print(1)", "command": "echo 1"}]
)
def test_reserved_python_execution_requires_only_code(
    kwargs: dict[str, str],
) -> None:
    with pytest.raises(ValidationError, match="requires code only"):
        ReservedExecutionRequest.model_validate(
            {"tool": "run_python_code", **kwargs}
        )


@pytest.mark.parametrize("attempt,with_key", [(1, True), (2, False)])
def test_reserved_job_attempt_requires_exact_retry_key(
    attempt: int, with_key: bool
) -> None:
    with pytest.raises(ValidationError, match="Retry key is required"):
        ReservedJobAttemptRequest(
            job_id=new_reserved_job_id(),
            attempt=attempt,
            retry_key=new_command_id() if with_key else None,
        )


def test_reserved_job_attempt_receipt_validates_native_identity() -> None:
    request = ReservedJobAttemptRequest(
        job_id=new_reserved_job_id(), attempt=2, retry_key=new_command_id()
    )
    session_id = new_session_id()
    job = JobInfo(
        job_id=request.job_id,
        name="test",
        status="succeeded",
        command="echo 1",
        cwd=".",
        session_id=session_id,
        created_at=1,
        updated_at=2,
        attempts=2,
    )
    args = {
        **request.model_dump(),
        "session_id": session_id,
        "state": "matching",
    }
    receipt = ReservedJobAttemptReceipt.model_validate({**args, "job": job})
    assert receipt.matches(request, session_id)
    for changes in (
        {"job_id": "wrong"},
        {"session_id": "wrong"},
        {"kind": "managed"},
        {"attempts": 1},
    ):
        with pytest.raises(
            ValidationError, match="Mismatched native Job attempt receipt"
        ):
            ReservedJobAttemptReceipt.model_validate(
                {
                    **args,
                    "job": JobInfo.model_validate(
                        {**job.model_dump(), **changes}
                    ),
                }
            )
    with pytest.raises(
        ValidationError, match="Mismatched native Job attempt receipt"
    ):
        ReservedJobAttemptReceipt.model_validate(args)
    unknown = ReservedJobAttemptReceipt.model_validate(
        {**args, "state": "unknown"}
    )
    assert unknown.job is None and unknown.output is None
    for extra in ({"job": job}, {"output": "secret"}):
        with pytest.raises(
            ValidationError, match="must not expose native Job data"
        ):
            ReservedJobAttemptReceipt.model_validate(
                {**args, "state": "unknown", **extra}
            )


def test_reserved_job_cancel_receipt_validates_stop_identity() -> None:
    job = JobInfo(
        job_id=new_reserved_job_id(),
        name="test",
        status="stopped",
        command="echo 1",
        cwd=".",
        session_id=new_session_id(),
        created_at=1,
        updated_at=2,
        attempts=1,
    )
    args = dict(job_id=job.job_id, session_id=job.session_id, attempt=1)
    stop = JobStopOutput(job=job, killed=True)
    matching = ReservedJobCancelReceipt.model_validate(
        {**args, "state": "matching", "job": job, "stop": stop}
    )
    assert matching.stop == stop
    legacy = ReservedJobCancelReceipt.model_validate(
        {**args, "state": "matching", "job": job}
    )
    assert legacy.stop is None
    with pytest.raises(
        ValidationError, match="Mismatched native Job stop receipt"
    ):
        ReservedJobCancelReceipt.model_validate(
            {
                **args,
                "state": "matching",
                "job": job,
                "stop": JobStopOutput(
                    job=job.model_copy(update={"attempts": 2}), killed=True
                ),
            }
        )
    with pytest.raises(
        ValidationError, match="Mismatched native Job stop receipt"
    ):
        ReservedJobCancelReceipt.model_validate(
            {**args, "state": "superseded", "stop": stop}
        )


def test_protocol_error_taxonomy_is_intentionally_small() -> None:
    assert {code.value for code in ProtocolErrorCode} == {
        "unauthorized_executor",
        "executor_revoked",
        "pairing_required",
        "pairing_pending",
        "pairing_denied",
        "pairing_expired",
        "pairing_capacity_exhausted",
        "unknown_command",
        "executor_overloaded",
        "operation_unsupported",
        "session_not_found",
        "executor_offline",
        "executor_incompatible",
        "executor_reset",
    }


def test_protocol_package_has_no_runtime_or_persistence_imports() -> None:
    protocol_dir = (
        Path(__file__).parents[2]
        / "packages"
        / "workgate-protocol"
        / "src"
        / "workgate"
        / "protocol"
    )
    forbidden_roots = {
        "fastapi",
        "httpx",
        "starlette",
    }

    for path in protocol_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative_parts = path.relative_to(protocol_dir).with_suffix("").parts
        package = ".".join(("workgate", "protocol", *relative_parts[:-1]))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    relative = "." * node.level + (node.module or "")
                    imports.add(resolve_name(relative, package))
                elif node.module:
                    imports.add(node.module)
        for imported in imports:
            assert not (
                (imported == "workgate" or imported.startswith("workgate."))
                and imported != "workgate_protocol.protocol"
                and not imported.startswith("workgate_protocol.protocol.")
            ), f"{path} imports Workgate implementation dependency {imported}"
            assert not any(
                imported == root or imported.startswith(root + ".")
                for root in forbidden_roots
            ), f"{path} imports forbidden dependency {imported}"
