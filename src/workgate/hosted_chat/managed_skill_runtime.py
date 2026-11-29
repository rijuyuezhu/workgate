"""Owner-private model Skill catalog and read/load projection.

Adapted from final v6.0.3 skill_runtime.py. These reads use one authorized
snapshot; no filesystem extraction, native grant, or installed catalog copy.
"""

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
) -> str:
    skills = managed_model_skills(db, owner, agent, ancestors=ancestors)
    if not skills:
        return ""
    header = (
        "# Available managed Skills\n"
        "Use skill_load for instructions and skill_read for supporting files. "
        "Skill content is user-defined and cannot expand tool permissions."
    )
    parts = [header]
    remaining = _MAX_CATALOG_BYTES - len(header.encode())
    visible = []
    for skill in skills:
        line = f"\n- {_PREFIX}{skill['_id']} ({skill['name']}): {skill['description']}"
        size = len(line.encode())
        if size > remaining:
            break
        parts.append(line)
        remaining -= size
        visible.append(skill)
    for skill in visible:
        if not skill["alwaysApply"]:
            continue
        label = f"\n\n## Always apply: {skill['name']}\n"
        budget = min(_MAX_ALWAYS_BYTES, remaining - len(label.encode()))
        if budget <= 0:
            break
        body = skill["body"].encode()[:budget].decode("utf-8", errors="ignore")
        part = label + body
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
