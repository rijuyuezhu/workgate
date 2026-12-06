"""Native external MCP selection policy (upstream v6.0.3 H5/Q5).

Preferences are not capabilities. A later dispatch adapter must still enforce
live Agent Bridge registration, ownership, scope, approval and actor leases.
None represents all registered servers; an empty set represents no servers.
"""

import json
from collections.abc import Sequence
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from workgate_core.agent_bridge.state import load_agent_manifest

_GLOBAL_KEY = "conversation.features.global"
_CHAT_PREFIX = "conversation.permissions."


def validate_mcp_servers(value: Any) -> list[str] | None:
    """Keep WorkGate manifest names exact, including non-ASCII names."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 128:
        raise ValueError("Invalid external MCP server selection")
    if any(
        not isinstance(name, str)
        or not name.strip()
        or len(name) > 128
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        for name in value
    ) or len(set(value)) != len(value):
        raise ValueError("Invalid external MCP server selection")
    return list(value)


def validate_feature_preferences(payload: Any) -> dict:
    if (
        not isinstance(payload, dict)
        or not payload
        or set(payload) - {"web", "mcp", "mcpServers", "memory"}
    ):
        raise ValueError("Invalid feature preferences")
    result = {}
    for key in ("web", "mcp", "memory"):
        if key in payload:
            if type(payload[key]) is not bool:
                raise ValueError(f"{key} must be a boolean")
            result[key] = payload[key]
    if "mcpServers" in payload:
        result["mcpServers"] = validate_mcp_servers(payload["mcpServers"])
    return result


def effective_mcp_preference(
    db: Connection, owner: str, conversation_id: str | None
) -> tuple[bool, list[str] | None]:
    """Resolve global then chat preferences from the caller's read snapshot."""
    enabled = True
    servers = None
    keys = [_GLOBAL_KEY]
    if conversation_id is not None:
        keys.append(_CHAT_PREFIX + conversation_id)
    for key in keys:
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?", (owner, key)
        ).fetchone()
        if row is None:
            continue
        saved = json.loads(row[0])
        if not isinstance(saved, dict):
            raise ValueError("Invalid persisted feature preferences")
        if "mcp" in saved:
            if type(saved["mcp"]) is not bool:
                raise ValueError("Invalid persisted MCP preference")
            enabled = saved["mcp"]
        if "mcpServers" in saved:
            servers = validate_mcp_servers(saved["mcpServers"])
    return enabled, servers


def effective_memory_preference(
    db: Connection, owner: str, conversation_id: str | None
) -> bool:
    """Resolve global then chat memory preference from the caller's read snapshot."""
    enabled = True
    keys = [_GLOBAL_KEY]
    if conversation_id is not None:
        keys.append(_CHAT_PREFIX + conversation_id)
    for key in keys:
        row = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key=?", (owner, key)
        ).fetchone()
        if row is None:
            continue
        saved = json.loads(row[0])
        if not isinstance(saved, dict):
            raise ValueError("Invalid persisted feature preferences")
        if "memory" in saved:
            if type(saved["memory"]) is not bool:
                raise ValueError("Invalid persisted memory preference")
            enabled = saved["memory"]
    return enabled


def effective_mcp_servers(
    db: Connection,
    owner: str,
    conversation_id: str,
    agents: Sequence[dict | None],
) -> frozenset[str] | None:
    """Intersect all live Agent ceilings; never widen a parent selection."""
    enabled, preference = effective_mcp_preference(db, owner, conversation_id)
    if not enabled:
        return frozenset()
    selected = None if preference is None else frozenset(preference)
    for agent in agents:
        ceiling = validate_mcp_servers((agent or {}).get("mcp_servers"))
        if ceiling is not None:
            selected = (
                frozenset(ceiling)
                if selected is None
                else selected.intersection(ceiling)
            )
    return selected


def control_mcp_catalog(config_dir: Path, *, enabled: bool) -> dict:
    """Project configured Control HTTP identities, without probing or granting access."""
    if not enabled:
        return {"enabled": False, "servers": []}
    manifest = load_agent_manifest(config_dir, read_only=True)
    if manifest.status != "loaded":
        return {"enabled": True, "servers": []}
    servers = []
    for name, config in sorted(manifest.data.mcp_servers.items()):
        if config.type != "http":
            continue
        try:
            validate_mcp_servers([name])
        except ValueError:
            continue
        servers.append(
            {"name": name, "plane": "control", "enabled": config.enabled}
        )
    return {"enabled": True, "servers": servers}
