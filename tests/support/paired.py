from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from pydantic import JsonValue, TypeAdapter

from workgate_control.control.runtime import (
    ControlRuntime,
    build_control_runtime,
)
from workgate_control.control.state import ExecutorTrustRecord
from workgate_core.config.executor import resolve_executor_config
from workgate_core.config.settings import Settings
from workgate_core.persistence import use_state_store
from workgate_core.utils.serialization import to_jsonable
from workgate_executor.executor.connection import operation_error_from_exception
from workgate_executor.executor.runtime import (
    ExecutorRuntime,
    build_executor_runtime,
)
from workgate_protocol.protocol.credentials import (
    executor_credential_verifier,
    new_executor_credential,
)
from workgate_protocol.protocol.executor import ExecutorCommand, ExecutorResult
from workgate_protocol.protocol.ids import new_command_id, new_executor_id

_JSON_VALUE = TypeAdapter(JsonValue)


@dataclass
class PairedControlHarness:
    """Test-only direct executor bridge with execution-session semantics."""

    control: ControlRuntime
    executor: ExecutorRuntime
    executor_id: str

    async def is_online(self, executor_id: str) -> bool:
        return executor_id == self.executor_id

    async def inventory(self, executor_id: str):
        if executor_id != self.executor_id:
            return None
        return await self.executor._build_reconnect_hello()

    async def call(
        self,
        executor_id: str,
        op: str,
        args: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
        queue_timeout_s: float | None = None,
    ) -> ExecutorResult:
        _ = timeout_s, queue_timeout_s
        if executor_id != self.executor_id:
            raise RuntimeError(f"executor {executor_id!r} is offline")
        command = ExecutorCommand(
            id=new_command_id(),
            op=op,
            session_id=session_id,
            args=args or {},
        )
        with use_state_store(self.executor.services.state_store):
            try:
                value = await self.executor._execute_protocol_command(command)
            except Exception as exc:
                return ExecutorResult(
                    id=command.id,
                    ok=False,
                    error=operation_error_from_exception(exc),
                )
            return ExecutorResult(
                id=command.id,
                ok=True,
                result=_JSON_VALUE.validate_python(to_jsonable(value)),
            )


def build_paired_control_harness(
    settings: Settings,
    *,
    executor_state_dir: Path | None = None,
) -> PairedControlHarness:
    """Build one control plus an eligible executor without a local-control fallback."""
    import os

    if os.environ.get("WORKGATE_TEST_EXECUTOR") == "rust":
        from tests.support.rust_paired import build_rust_paired_control_harness

        return cast(Any, build_rust_paired_control_harness(settings))
    control = build_control_runtime(settings)
    executor_settings = settings.model_copy(
        update={
            "state_dir": executor_state_dir
            or settings.state_dir.parent / f"{settings.state_dir.name}-executor"
        }
    )
    executor = build_executor_runtime(
        resolve_executor_config(executor_settings),
        enable_control_connection=False,
    )
    executor_id = str(new_executor_id())
    credential = new_executor_credential()
    control.control_state.start()
    control.control_state.put_executor(
        ExecutorTrustRecord(
            executor_id=executor_id,
            name="test-executor",
            credential_verifier=executor_credential_verifier(credential),
            created_at=1.0,
        )
    )
    harness = PairedControlHarness(control, executor, executor_id)
    transport = cast(Any, control.executor_transport)
    transport.is_online = harness.is_online
    transport.inventory = harness.inventory
    transport.call = harness.call
    return harness


def build_paired_mcp(settings: Settings):
    """Build the public MCP adapter over one test-only paired executor."""
    from workgate_control.control.mcp.app import build_mcp

    harness = build_paired_control_harness(settings)
    return build_mcp(runtime=harness.control), harness


def build_paired_http_app(settings: Settings):
    """Build the public REST adapter over one test-only paired executor."""
    from workgate_control.control.http.app import build_http_app

    harness = build_paired_control_harness(settings)
    return build_http_app(runtime=harness.control), harness
