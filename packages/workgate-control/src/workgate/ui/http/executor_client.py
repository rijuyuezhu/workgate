"""Narrow WebUI helper for invoking internal operations on an eligible executor."""

from typing import Any, Protocol, cast

from pydantic import JsonValue

from workgate_protocol.errors import exception_from_tool_error


class _SessionCoordinatorLike(Protocol):
    async def select_executor(self, executor_id: str | None) -> str: ...


class _ExecutorCallErrorLike(Protocol):
    code: str
    message: str
    data: Any


class _ExecutorCallResultLike(Protocol):
    ok: bool
    result: JsonValue
    error: _ExecutorCallErrorLike | None


class _ExecutorTransportLike(Protocol):
    async def call(
        self,
        executor_id: str,
        op: str,
        args: dict[str, JsonValue],
    ) -> _ExecutorCallResultLike: ...


class _UIExecutorRuntimeLike(Protocol):
    session_coordinator: _SessionCoordinatorLike
    executor_transport: _ExecutorTransportLike


async def resolve_ui_executor(
    runtime: _UIExecutorRuntimeLike, executor_id: str | None
) -> str:
    """Resolve an explicit or uniquely eligible executor for a WebUI call."""
    return await runtime.session_coordinator.select_executor(executor_id)


async def call_ui_executor(
    runtime: _UIExecutorRuntimeLike,
    executor_id: str | None,
    op: str,
    args: dict[str, JsonValue] | None = None,
) -> tuple[str, JsonValue]:
    """Call one explicitly named internal UI operation on an eligible executor."""
    resolved_executor_id = await resolve_ui_executor(runtime, executor_id)
    result = await runtime.executor_transport.call(
        resolved_executor_id, op, args or {}
    )
    if result.ok:
        return resolved_executor_id, result.result
    assert result.error is not None
    if result.error.data is not None:
        raise exception_from_tool_error(cast(dict[str, Any], result.error.data))
    raise RuntimeError(f"{result.error.code}: {result.error.message}")
