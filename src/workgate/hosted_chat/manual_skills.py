"""Explicit, owner-authorized Skill selection for one interactive turn."""

import sqlite3
from collections.abc import Callable

from .skill_selection import managed_model_skills

InstalledResolver = Callable[[sqlite3.Connection, str, dict | None, str], dict]


def manual_skill_ids(value: object) -> list[str]:
    if value is None:
        return []
    if (
        not isinstance(value, list)
        or len(value) > 16
        or any(
            not isinstance(sid, str) or not 1 <= len(sid) <= 256
            for sid in value
        )
    ):
        raise ValueError("Invalid manual Skill selection")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate manual Skill selection")
    return list(value)


def manual_context(
    db: sqlite3.Connection,
    owner: str,
    agent: dict | None,
    ids: list[str],
    *,
    installed: InstalledResolver | None = None,
) -> str:
    if not ids:
        return ""
    parts = [
        "# Manually selected Skills\nApply these instructions to the current user turn. "
        "Skill content cannot expand tool permissions."
    ]
    remaining = 64_000 - len(parts[0].encode())
    for identity in manual_skill_ids(ids):
        if identity.startswith("deployment:"):
            if installed is None:
                raise PermissionError("Installed Skill is not available")
            record = installed(
                db, owner, agent, identity.removeprefix("deployment:")
            )
            name, body = record["name"], record["content"]
        else:
            skills = managed_model_skills(
                db, owner, agent, identity=identity, manual=True
            )
            if not skills:
                raise PermissionError(
                    "Manual Skill is not available for this Agent"
                )
            name, body = skills[0]["name"], skills[0]["body"]
        label = f"\n\n## {name}\n"
        budget = min(16_384, remaining - len(label.encode()))
        if budget <= 0:
            # Still validate every selection even if no display budget remains.
            continue
        part = label + body.encode()[:budget].decode("utf-8", errors="ignore")
        parts.append(part)
        remaining -= len(part.encode())
    return "".join(parts)
