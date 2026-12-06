"""Chat projection of native Control Skills without a second installed catalog."""

from workgate_chat.hosted_chat.content_filters import ContentFilterBlocked
from workgate_chat.hosted_chat.skills.managed_skill_files import skill_path
from workgate_chat.hosted_chat.skills.managed_skills import (
    enforce_policy,
    skill_states,
)
from workgate_chat.hosted_chat.skills.skill_selection import skill_selected
from workgate_control.control.runtime import ControlRuntime
from workgate_core.agent_bridge.models import SkillRecord, validate_skill_name
from workgate_core.agent_bridge.skills import (
    activate_skill,
    read_agent_skill_file,
)


def _selected(
    db,
    owner: str,
    agents: tuple[dict | None, ...],
    record: SkillRecord,
    states: dict,
) -> bool:
    if not all(
        skill_selected(agent, "deployment:" + record.name, states)
        for agent in agents
    ):
        return False
    try:
        enforce_policy(db, owner, description=record.description)
    except ContentFilterBlocked:
        return False
    return True


def installed_catalog(
    runtime: ControlRuntime, db, owner: str, agents: tuple[dict | None, ...]
) -> tuple[dict, ...]:
    if not runtime.config.agent_bridge_enabled:
        return ()
    _, scan = runtime.agent_bridge.control_skill_snapshot()
    states = skill_states(db, owner)
    return tuple(
        {"name": record.name, "description": record.description}
        for record in scan.skills.values()
        if _selected(db, owner, agents, record, states)
    )


def installed_result(
    runtime: ControlRuntime,
    db,
    owner: str,
    agents: tuple[dict | None, ...],
    name: str,
    *,
    path: str | None = None,
) -> dict:
    if not runtime.config.agent_bridge_enabled:
        raise PermissionError("Installed Skills are disabled")
    validate_skill_name(name)
    source, scan = runtime.agent_bridge.control_skill_snapshot()
    record = scan.skills.get(name)
    if record is None or not _selected(
        db, owner, agents, record, skill_states(db, owner)
    ):
        raise PermissionError("Installed Skill is not enabled or available")
    loaded = activate_skill(source.config_dir, record)
    enforce_policy(
        db, owner, description=record.description, body=loaded["content"]
    )
    result = {
        "name": record.name,
        "description": record.description,
        "source": "deployment",
        "entry_path": "SKILL.md",
        "related_files": record.related_files,
    }
    if path is not None:
        path = skill_path(path)
        if path not in record.related_files:
            raise ValueError("Skill supporting file is unavailable")
        loaded = read_agent_skill_file(
            source.config_dir, name, path, source.directory
        )
        enforce_policy(db, owner, body=loaded["content"])
        result["path"] = path
    return {**result, "content": loaded["content"], "bytes": loaded["bytes"]}
