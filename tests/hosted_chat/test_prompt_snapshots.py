"""Tests for immutable per-conversation prompt snapshots (#475)."""

from workgate_chat.hosted_chat.prompt_snapshots import (
    automatic_context,
    load_manual_skill_context,
    save_manual_skill_context,
)
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository

OWNER = "alice"


def _seed_conversation(db: SQLiteDatabase, cid: str = "conv-1") -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO conversations(id,owner,title,metadata,created_at,updated_at) "
            "VALUES(?,?,?,?,1,1)",
            (cid, OWNER, "Title", "{}"),
        )


def test_automatic_context_freezes_empty_and_nonempty_and_respects_scopes(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path)
    _seed_conversation(db, "conv-1")
    repo = WorkspaceRepository(db)

    # Missing conversation returns empty without calling build.
    calls = 0

    def build_missing() -> str:
        nonlocal calls
        calls += 1
        return "should-not-run"

    assert (
        automatic_context(
            db, OWNER, "missing", "missing", None, "memory", build_missing
        )
        == ""
    )
    assert calls == 0

    # Empty fragment is frozen: subsequent calls do not rebuild.
    built_empty = 0

    def build_empty() -> str:
        nonlocal built_empty
        built_empty += 1
        return "" if built_empty == 1 else "later-memory"

    assert (
        automatic_context(
            db, OWNER, "conv-1", "conv-1", None, "memory", build_empty
        )
        == ""
    )
    assert (
        automatic_context(
            db, OWNER, "conv-1", "conv-1", None, "memory", build_empty
        )
        == ""
    )
    assert built_empty == 1

    # Content filter policy change creates a new scope boundary.
    repo.save_setting(
        OWNER,
        "webui.filters.config",
        {"enabled": True, "rules": [{"pattern": "secret"}]},
    )
    assert (
        automatic_context(
            db, OWNER, "conv-1", "conv-1", None, "memory", build_empty
        )
        == "later-memory"
    )
    assert built_empty == 2

    # Concurrent project move during build returns "" instead of freezing stale scope.
    def move_during_build() -> str:
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO projects(id,owner,name,description,metadata,created_at,updated_at) "
                "VALUES('proj-1',?,'P','','{}',1,1)",
                (OWNER,),
            )
            conn.execute(
                "UPDATE conversations SET project_id='proj-1' WHERE id='conv-1'"
            )
        return "stale-text"

    assert (
        automatic_context(
            db,
            OWNER,
            "conv-1",
            "conv-1",
            {"id": "agent-1", "memory_scope": "agent"},
            "memory",
            move_during_build,
        )
        == ""
    )


def test_automatic_context_skills_scopes_and_manual_skill_cascade(
    tmp_path,
) -> None:
    db = SQLiteDatabase(tmp_path)
    _seed_conversation(db, "conv-s")
    skills = ManagedSkills(db)
    sid = skills.create(
        OWNER,
        {"name": "s1", "description": "d", "body": "v1", "alwaysApply": True},
    )["_id"]

    # Skills disabled on agent -> scope="none", frozen.
    agent_disabled = {"id": "a1", "skills_enabled": False}
    assert (
        automatic_context(
            db, OWNER, "conv-s", "conv-s", agent_disabled, "skills", lambda: "x"
        )
        == "x"
    )

    # Skills selected on agent -> scope="selected", frozen across body edits, invalidated on disable.
    agent_selected = {
        "id": "a1",
        "skills_enabled": True,
        "skills": [sid],
    }
    counter = 0

    def build_skills() -> str:
        nonlocal counter
        counter += 1
        return f"catalog-{counter}"

    assert (
        automatic_context(
            db,
            OWNER,
            "conv-s",
            "conv-s",
            agent_selected,
            "skills",
            build_skills,
        )
        == "catalog-1"
    )
    # Normal body edit keeps frozen snapshot.
    skills.update(OWNER, sid, {"expectedVersion": 1, "body": "v2"})
    assert (
        automatic_context(
            db,
            OWNER,
            "conv-s",
            "conv-s",
            agent_selected,
            "skills",
            build_skills,
        )
        == "catalog-1"
    )
    # Explicit disable invalidates scope immediately.
    skills.update_states(OWNER, {sid: False})
    assert (
        automatic_context(
            db,
            OWNER,
            "conv-s",
            "conv-s",
            agent_selected,
            "skills",
            build_skills,
        )
        == "catalog-2"
    )

    # Manual skill context storage + empty no-op + ON DELETE CASCADE.
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO messages(id,conversation_id,role,text,content,metadata,created_at,updated_at) "
            "VALUES('msg-1','conv-s','user','hi','{}','{}',1,1)"
        )
        save_manual_skill_context(conn, "msg-1", "")
        assert load_manual_skill_context(conn, "msg-1") is None
        save_manual_skill_context(conn, "msg-1", "frozen manual skill")
        assert load_manual_skill_context(conn, "msg-1") == "frozen manual skill"
        conn.execute("DELETE FROM messages WHERE id='msg-1'")
        assert load_manual_skill_context(conn, "msg-1") is None
