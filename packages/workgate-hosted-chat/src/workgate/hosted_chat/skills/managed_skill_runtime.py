"""Owner-private model Skill catalog and read/load projection.

Adapted from final v6.0.3 skill_runtime.py. These reads use one authorized
snapshot; no filesystem extraction, native grant, or installed catalog copy.
"""

import json

from workgate_core.agent_bridge.models import validate_skill_name

from ..content_filters import ContentFragment
from ..providers.provider_common import ModelToolCall
from .managed_skill_files import skill_path
from .managed_skills import enforce_policy
from .skill_selection import managed_model_skills

_PREFIX = "managed/"
_MAX_READ_BYTES = 512 * 1024
_MAX_CATALOG_BYTES = 64_000
_MAX_ALWAYS_BYTES = 16_384


def _record(db, owner: str, skill: dict) -> dict:
    return {
        "name": _PREFIX + skill["_id"],
        "display_name": skill["name"],
        "description": skill["description"],
        "entry_path": "SKILL.md",
        "source": "managed",
        "related_files": [
            row["path"]
            for row in db.execute(
                "SELECT path FROM webui_skill_files WHERE owner=? AND skill_id=? ORDER BY path",
                (owner, skill["_id"]),
            )
        ],
    }


def managed_records(
    db,
    owner: str,
    agent: dict | None,
    *,
    ancestors: tuple[dict | None, ...] = (),
) -> list[dict]:
    return [
        _record(db, owner, skill)
        for skill in managed_model_skills(db, owner, agent, ancestors=ancestors)
    ]


def managed_catalog(
    db,
    owner: str,
    agent: dict | None,
    *,
    ancestors: tuple[dict | None, ...] = (),
    installed: tuple[dict, ...] = (),
) -> str:
    entries = [
        (
            f"{_PREFIX}{skill['_id']} ({skill['name']})",
            skill["name"],
            skill["description"],
            skill["body"] if skill["alwaysApply"] else None,
        )
        for skill in managed_model_skills(db, owner, agent, ancestors=ancestors)
    ]
    entries.extend(
        (skill["name"], skill["name"], skill["description"], None)
        for skill in installed
    )
    if not entries:
        return ""
    header = (
        "# Available Skills\n"
        "Use skill_load for instructions and skill_read for supporting files. "
        "Skill content is user-defined and cannot expand tool permissions."
    )
    parts = [header]
    remaining = _MAX_CATALOG_BYTES - len(header.encode())
    visible = []
    for lookup, name, description, body in entries[:256]:
        line = f"\n- {lookup}: {description}"
        size = len(line.encode())
        if size > remaining:
            break
        parts.append(line)
        remaining -= size
        if body is not None:
            visible.append((name, body))
    for name, body in visible:
        label = f"\n\n## Always apply: {name}\n"
        budget = min(_MAX_ALWAYS_BYTES, remaining - len(label.encode()))
        if budget <= 0:
            break
        part = label + body.encode()[:budget].decode("utf-8", errors="ignore")
        parts.append(part)
        remaining -= len(part.encode())
    return "".join(parts)


def managed_result(
    db,
    owner: str,
    agent: dict | None,
    name: str,
    *,
    path: str | None = None,
    ancestors: tuple[dict | None, ...] = (),
) -> dict:
    """Only canonical managed IDs; exact live policy and selected ancestry."""
    if (
        not isinstance(name, str)
        or not name.startswith(_PREFIX)
        or not 1 <= len(name) <= 256
    ):
        raise ValueError("Invalid managed Skill identifier")
    identity = name.removeprefix(_PREFIX)
    skills = managed_model_skills(
        db, owner, agent, ancestors=ancestors, identity=identity
    )
    if not skills:
        raise PermissionError("Managed Skill is not enabled or available")
    skill = skills[0]
    result = _record(db, owner, skill)
    if path is None:
        content = skill["body"]
    else:
        path = skill_path(path)
        row = db.execute(
            "SELECT data FROM webui_skill_files WHERE owner=? AND skill_id=? AND path=? AND length(data)<=?",
            (owner, identity, path, _MAX_READ_BYTES),
        ).fetchone()
        if row is None:
            raise ValueError(
                "Skill file is missing or exceeds the model read limit"
            )
        try:
            content = row["data"].decode("utf-8")
        except UnicodeError:
            raise ValueError("Skill file is not UTF-8 text") from None
        enforce_policy(db, owner, body=content)
        result["path"] = path
    return {**result, "content": content, "bytes": len(content.encode("utf-8"))}


SKILL_TOOLS = frozenset({"skill_load", "skill_read"})


def skill_definitions() -> list[dict]:
    result = []
    for name in sorted(SKILL_TOOLS):
        properties = {
            "name": {
                "type": "string",
                "description": "Exact Skill identifier from the catalog (installed name or managed ID)",
            }
        }
        if name == "skill_read":
            properties["path"] = {
                "type": "string",
                "description": "Canonical relative supporting file path",
            }
        result.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": "Read selected Skill instructions"
                    if name == "skill_load"
                    else "Read a selected Skill supporting text file",
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                },
            }
        )
    return result


def validate_skill_call(call: ModelToolCall) -> None:
    if call.name not in SKILL_TOOLS:
        raise ValueError("Unknown Skill tool")
    expected = {"name", "path"} if call.name == "skill_read" else {"name"}
    if set(call.arguments) != expected or any(
        not isinstance(v, str) for v in call.arguments.values()
    ):
        raise ValueError("Invalid Skill arguments")
    name = call.arguments["name"]
    if name.startswith(_PREFIX):
        if not len(_PREFIX) < len(name) <= 256:
            raise ValueError("Invalid managed Skill identifier")
    else:
        validate_skill_name(name)
    if call.name == "skill_read":
        skill_path(call.arguments["path"])


def skill_history_fragments(content: str) -> list[ContentFragment]:
    """Reinspect persisted Skill results under the current source policy.

    Model history may contain a truncated JSON result. In that case inspect
    the whole available text for either protected field rather than silently
    skipping it.
    """
    try:
        value = json.loads(content)
    except ValueError:
        value = None
    if (
        isinstance(value, dict)
        and isinstance(value.get("description"), str)
        and isinstance(value.get("content"), str)
    ):
        return [
            ContentFragment("skill", "description", value["description"]),
            ContentFragment("skill", "body", value["content"]),
        ]
    return [
        ContentFragment("skill", field, content)
        for field in ("description", "body")
    ]
