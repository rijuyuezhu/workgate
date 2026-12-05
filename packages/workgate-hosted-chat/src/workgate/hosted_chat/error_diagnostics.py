"""Safe, structured generation error diagnostics without secret leakage."""

import json
import traceback
from pathlib import Path

from .context.compaction import SummaryResponseError
from .providers.provider_errors import ProviderStreamError

_KNOWN_SAFETY_REASONS = frozenset(
    {
        "Assembled model context was blocked by content protection",
        "Summary context was blocked by content protection",
        "Generation actor lease expired or was replaced",
        "Web search is disabled for this conversation",
        "run_in_background was not enabled for this tool",
        "Background execution is disabled in this child context",
        "Agent session authorization has expired",
        "Agent generation has been cancelled",
        "Agent authorization is no longer available",
        "Native Task does not belong to this conversation",
        "Native Session does not belong to this conversation",
        "Native Session does not belong to this conversation and Executor",
        "Native Job does not belong to this conversation",
        "Native Shell does not belong to this conversation",
        "Managed copy Session does not belong to this conversation and Executor",
        "Approved tool checkpoint is missing persisted outcomes",
        "Handoff commands require an active StateGraph node",
    }
)


def _format_frames(tb: object) -> str:
    if tb is None:
        return ""
    frames = traceback.extract_tb(tb)[-12:]  # type: ignore[arg-type]
    return "\n".join(
        f"  at {Path(frame.filename).name}:{frame.lineno} in {frame.name}"
        for frame in frames
    )


def generation_failure(exc: Exception, run_id: str) -> str:
    """Serialize a bounded, secret-free diagnostic payload for a failed run."""
    exc_type = type(exc).__name__
    if isinstance(exc, ProviderStreamError):
        headline = str(exc)
    else:
        reason = str(exc) if str(exc) in _KNOWN_SAFETY_REASONS else ""
        headline = (
            f"{exc_type}: {reason}"
            if reason
            else f"Generation failed ({exc_type})"
        )
    details = f"Run ID: {run_id}\nError type: {exc_type}"
    if isinstance(exc, SummaryResponseError) and exc.diagnostics:
        details += "\n" + "\n".join(exc.diagnostics)
    if isinstance(exc, ProviderStreamError):
        for field in (
            "code",
            "type",
            "status",
            "param",
            "request_id",
            "message",
        ):
            if val := exc.fields.get(field):
                details += f"\nProvider {field}: {val}"
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        details += f"\nHTTP status: {status}"
    stack = _format_frames(exc.__traceback__)
    if stack:
        details += "\nStack (most recent call last):\n" + stack
    # Preserve wrapped exception locations without exposing arbitrary messages,
    # locals, arguments, or provider bodies. Only explicit causes are included.
    cause = exc.__cause__
    seen = {id(exc)}
    for _ in range(3):
        if cause is None or id(cause) in seen:
            break
        seen.add(id(cause))
        details += "\nCaused by: " + type(cause).__name__
        cause_stack = _format_frames(cause.__traceback__)
        if cause_stack:
            details += "\n" + cause_stack
        cause = cause.__cause__
    return json.dumps(
        {
            "type": "lsm_generation_error",
            "message": headline,
            "details": details,
        },
        ensure_ascii=False,
    )
