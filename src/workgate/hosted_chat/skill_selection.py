"""Live hosted Skill selection adapted from upstream v6.0.3 skill_runtime.py.

Installed Control Skills remain in Agent Bridge; this module does not grant
machine access or copy the installed catalog into SQLite.
"""

from ..agent_bridge.models import validate_skill_name
from .content_filters import ContentFilterBlocked
from .managed_skills import enforce_policy, present_skill, skill_states


def validate_skill_selection(db, owner: str, agent: dict) -> None:
    """Validate saved managed references within the Agent revision transaction."""
    for identity in agent.get("skills", []):
        if identity.startswith("deployment:"):
            # Deployment availability is resolved live by Agent Bridge.
            validate_skill_name(identity.removeprefix("deployment:"))
        elif (
            db.execute(
                "SELECT 1 FROM webui_skills WHERE id=? AND owner=?",
                (identity, owner),
            ).fetchone()
            is None
        ):
            raise ValueError("Selected Skill is not available")


def skill_selected(agent: dict | None, identity: str, states: dict) -> bool:
    if states.get(identity) is False:
        return False
    if agent is None:
        return True
    if agent.get("skills_enabled") is not True:
        return False
    selected = agent.get("skills", [])
    scope = agent.get("skills_scope", "selected" if selected else "all")
    return scope == "all" or (scope == "selected" and identity in selected)


def managed_model_skills(db, owner: str, agent: dict | None) -> list[dict]:
    """Resolve owner, selection, disable state and policy from one snapshot."""
    states = skill_states(db, owner)
    result = []
    for row in db.execute(
        "SELECT * FROM webui_skills WHERE owner=? ORDER BY updated_at DESC,id",
        (owner,),
    ):
        if not skill_selected(agent, row["id"], states):
            continue
        skill = present_skill(row, detail=True)
        if skill["disableModelInvocation"]:
            continue
        try:
            enforce_policy(
                db, owner, description=skill["description"], body=skill["body"]
            )
        except ContentFilterBlocked:
            continue
        result.append(skill)
    return result
