"""Pure DAG helpers for virtual model channels (leaf module, no internal imports)."""

from collections.abc import Callable
from typing import Any

STRATEGIES = (
    "priority",
    "round_robin",
    "weighted_round_robin",
    "least_connections",
    "least_latency",
)


def member_key(member: dict[str, Any]) -> tuple[str, str]:
    return (str(member["channel"]), str(member["model"]))


def direct_members(
    value: dict[str, Any],
    model: str,
    *,
    lookup: Callable[[str], dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    result: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for member in value.get("routes", {}).get(model, ()):
        try:
            stored = lookup(str(member["channel"]))
        except (ValueError, KeyError):
            continue
        if member["model"] in stored.get("models", ()):
            result.append((member, stored))
    return result


def physical_members(
    value: dict[str, Any],
    model: str | None,
    *,
    lookup: Callable[[str], dict[str, Any]],
    _path: frozenset[str] = frozenset(),
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    if not model:
        return []
    name = str(value.get("name", ""))
    if name in _path:
        return []
    next_path = _path | {name}
    result: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for member, stored in direct_members(value, model, lookup=lookup):
        if stored.get("provider") == "virtual":
            for leaf, leaf_stored in physical_members(
                stored, str(member["model"]), lookup=lookup, _path=next_path
            ):
                key = member_key(leaf)
                if key not in seen:
                    seen.add(key)
                    result.append((leaf, leaf_stored))
        else:
            key = member_key(member)
            if key not in seen:
                seen.add(key)
                result.append((member, stored))
    return result


def context_windows(
    value: dict[str, Any],
    *,
    lookup: Callable[[str], dict[str, Any]],
) -> dict[str, int]:
    """Conservative minimum context window across reachable physical members."""
    windows: dict[str, int] = {}
    for model in value.get("models", ()):
        found = [
            int(stored["model_contexts"][member["model"]])
            for member, stored in physical_members(value, model, lookup=lookup)
            if isinstance(
                (stored.get("model_contexts") or {}).get(member["model"]), int
            )
        ]
        if found:
            windows[str(model)] = min(found)
    return windows
