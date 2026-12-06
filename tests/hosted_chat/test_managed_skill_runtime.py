import pytest
from tests.hosted_chat.test_content_filters import _policy

from workgate_chat.hosted_chat.content_filters import ContentFilterBlocked
from workgate_chat.hosted_chat.skills.managed_skill_files import (
    ManagedSkillFiles,
)
from workgate_chat.hosted_chat.skills.managed_skill_runtime import (
    managed_catalog,
    managed_records,
    managed_result,
)
from workgate_chat.hosted_chat.skills.managed_skills import ManagedSkills
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


@pytest.fixture
def state(tmp_path):
    db = SQLiteDatabase(tmp_path)
    repo = ManagedSkills(db)
    first = repo.create(
        "alice",
        {
            "name": "review",
            "description": "Review changes",
            "body": "Read carefully",
            "alwaysApply": True,
        },
    )
    second = repo.create(
        "alice",
        {
            "name": "hidden",
            "description": "Hidden",
            "body": "private",
            "frontmatter": {"disable-model-invocation": True},
        },
    )
    foreign = repo.create(
        "bob", {"name": "review", "description": "Foreign", "body": "foreign"}
    )
    files = ManagedSkillFiles(db)
    files.put_file(
        "alice",
        first["_id"],
        "note.txt",
        b"Bearer secret-token",
        expected_version=1,
    )
    files.put_file(
        "alice", first["_id"], "bin.dat", b"\xff", expected_version=2
    )
    return db, repo, files, first["_id"], second["_id"], foreign["_id"]


def test_catalog_and_read(state):
    db, _, _, first, hidden, foreign = state
    with db.read_snapshot() as conn:
        records = managed_records(conn, "alice", None)
        assert len(records) == 1 and records[0]["name"] == "managed/" + first
        assert records[0]["related_files"] == ["bin.dat", "note.txt"]
        catalog = managed_catalog(conn, "alice", None)
        assert first in catalog and "Read carefully" in catalog
        assert hidden not in catalog and foreign not in catalog
        result = managed_result(conn, "alice", None, "managed/" + first)
        assert result["content"] == "Read carefully"
        assert result["bytes"] == len(result["content"].encode())
        result = managed_result(
            conn, "alice", None, "managed/" + first, path="note.txt"
        )
        assert result["content"] == "Bearer secret-token"
        for sid in (hidden, foreign, "missing"):
            with pytest.raises(PermissionError):
                managed_result(conn, "alice", None, "managed/" + sid)
        for path in ("../note.txt", "SKILL.md", "missing", "bin.dat"):
            with pytest.raises(ValueError):
                managed_result(
                    conn, "alice", None, "managed/" + first, path=path
                )
        with pytest.raises(ValueError):
            managed_result(conn, "alice", None, "review")


def test_live_revocation_and_inheritance(state):
    db, repo, _, first, _, _ = state
    child = {"skills_enabled": True, "skills_scope": "all"}
    parent = {
        "skills_enabled": True,
        "skills_scope": "selected",
        "skills": [first],
    }
    with db.read_snapshot() as conn:
        assert managed_catalog(conn, "alice", child, ancestors=(parent,))
        assert managed_records(conn, "alice", child, ancestors=({},)) == []
        with pytest.raises(PermissionError):
            managed_result(
                conn, "alice", child, "managed/" + first, ancestors=({},)
            )
    WorkspaceRepository(db).save_setting(
        "alice", "webui.filters.config", _policy("skills")
    )
    with db.read_snapshot() as conn:
        assert managed_catalog(conn, "alice", child)
        with pytest.raises(ContentFilterBlocked):
            managed_result(
                conn, "alice", child, "managed/" + first, path="note.txt"
            )
    repo.update_states("alice", {first: False})
    with db.read_snapshot() as conn:
        assert not managed_catalog(conn, "alice", child)
        with pytest.raises(PermissionError):
            managed_result(conn, "alice", child, "managed/" + first)


def test_bounded_catalog_and_file(state, monkeypatch):
    from workgate_chat.hosted_chat.skills import (
        managed_skill_runtime as runtime,
    )

    db, repo, _, first, _, _ = state
    repo.update("alice", first, {"expectedVersion": 3, "body": "界" * 10000})
    with db.read_snapshot() as conn:
        catalog = managed_catalog(conn, "alice", None)
        assert len(catalog.encode()) <= runtime._MAX_CATALOG_BYTES
        assert (
            len(catalog.split("## Always apply: review\n")[1].encode())
            <= runtime._MAX_ALWAYS_BYTES
        )
        monkeypatch.setattr(runtime, "_MAX_CATALOG_BYTES", 250)
        assert len(managed_catalog(conn, "alice", None).encode()) <= 250
        monkeypatch.setattr(runtime, "_MAX_READ_BYTES", 1)
        with pytest.raises(ValueError, match="model read limit"):
            managed_result(
                conn, "alice", None, "managed/" + first, path="note.txt"
            )


def test_catalog_reserves_bounded_instruction_budget(state, monkeypatch):
    from workgate_chat.hosted_chat.skills import (
        managed_skill_runtime as runtime,
    )

    db, repo, _, first, _, _ = state
    ordinary = repo.create(
        "alice",
        {
            "name": "ordinary",
            "description": "Ordinary",
            "body": "do not inject",
        },
    )
    with db.read_snapshot() as conn:
        catalog = managed_catalog(conn, "alice", None)
        assert ordinary["_id"] in catalog
        assert "do not inject" not in catalog
        assert first in catalog and "Read carefully" in catalog
        monkeypatch.setattr(
            runtime,
            "_MAX_CATALOG_BYTES",
            len(catalog.split("\n\n## Always apply:")[0].encode()),
        )
        assert "Always apply:" not in managed_catalog(conn, "alice", None)
