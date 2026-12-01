"""Controller-local, cancellable waiting for Agent tool loops (#448)."""

import asyncio
import json
import time
from collections.abc import Callable, Mapping

SLEEP_TOOL_NAME = "sleep"

SLEEP_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": SLEEP_TOOL_NAME,
            "description": (
                "Wait without running a model or Executor. Use before polling an "
                "external service or retrying a transient failure; avoid busy polling. "
                "For long-running recurring work, prefer scheduled conversations."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 300,
                        "default": 10,
                        "description": "Seconds to wait (default 10, maximum 300).",
                    },
                },
                "additionalProperties": False,
            },
        },
    }
]


def sleep_seconds(arguments: Mapping[str, object]) -> float:
    """Validate and return bounded sleep duration in seconds (0..300)."""
    seconds = arguments.get("seconds", 10)
    if (
        set(arguments) - {"seconds"}
        or isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not 0 <= seconds <= 300
    ):
        raise ValueError("seconds must be a number between 0 and 300")
    return float(seconds)


async def invoke_sleep(
    seconds: float, check_grant: Callable[[], object]
) -> str:
    """Sleep asynchronously with responsive cancellation and periodic grant rechecks."""
    start = time.monotonic()
    deadline = start + seconds
    while True:
        check_grant()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 5.0))
    return json.dumps({"slept_seconds": round(time.monotonic() - start, 3)})
