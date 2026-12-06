"""Contract tests for the Python LibreChat-compatible persistence layer."""

from pathlib import Path

import pytest

from workgate_chat.hosted_chat.storage.bookmarks import Bookmarks
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository


@pytest.fixture
def repo(tmp_path: Path) -> WorkspaceRepository:
    return WorkspaceRepository(SQLiteDatabase(tmp_path))


def test_project_and_conversation_roundtrip(repo: WorkspaceRepository) -> None:
    project = repo.create_project(
        "user-a", "Research", "Experiments", color="blue"
    )
    assert len(project["_id"]) == 24
    assert project["color"] == "blue"
    convo = repo.create_conversation(
        "user-a",
        {
            "title": "Example",
            "projectId": project["_id"],
            "endpoint": "agents",
            "memory": True,
        },
    )
    assert convo["title"] == "Example"
    assert convo["memory"] is True
    assert convo["projectId"] == project["_id"]
    assert repo.conversation("user-b", convo["conversationId"]) is None
    assert repo.projects("user-a")["projects"][0]["_id"] == project["_id"]
    updated = repo.update_conversation(
        "user-a",
        convo["conversationId"],
        {"isArchived": True, "title": "Updated"},
    )
    assert updated is not None
    assert updated["isArchived"] is True
    assert updated["title"] == "Updated"
    assert (
        repo.conversations("user-a", archived=True)["conversations"][0]["title"]
        == "Updated"
    )
    assert repo.conversations("user-a")["conversations"] == []
    assert (
        repo.update_conversation(
            "user-b", convo["conversationId"], {"title": "Bypass"}
        )
        is None
    )
    assert repo.delete_project("user-b", project["_id"]) is False
    assert repo.delete_project("user-a", project["_id"]) is True
    current = repo.conversation("user-a", convo["conversationId"])
    assert current is not None and current["projectId"] is None


def test_messages_pagination_and_search(repo: WorkspaceRepository) -> None:
    cid = repo.create_conversation("owner", {"title": "南京大学"})[
        "conversationId"
    ]
    for i in range(8):
        repo.add_message(
            "owner",
            cid,
            {"role": "user", "text": f"南京大学问题 {i}", "messageId": f"m{i}"},
        )
    page1 = repo.messages("owner", cid, limit=3)
    page2 = repo.messages("owner", cid, limit=3, cursor=page1["nextCursor"])
    page3 = repo.messages("owner", cid, limit=3, cursor=page2["nextCursor"])
    assert len(page1["messages"]) == 3
    assert len(page2["messages"]) == 3
    assert len(page3["messages"]) == 2
    assert not set(m["messageId"] for m in page1["messages"]) & set(
        m["messageId"] for m in page2["messages"]
    )
    assert len(repo.search_messages("owner", "南京大")) == 8
    assert len(repo.search_messages("owner", "大学")) == 8
    assert repo.search_messages("another", "南京大") == []
    assert (
        len(repo.conversations("owner", search="南京大学")["conversations"])
        == 1
    )
    assert repo.delete_conversation("owner", cid) is True
    assert repo.search_messages("owner", "南京大") == []
    with pytest.raises(KeyError):
        repo.messages("owner", cid)


def test_conversation_owner_isolation(repo: WorkspaceRepository) -> None:
    cid = repo.create_conversation("alice", {"title": "Private"})[
        "conversationId"
    ]
    with pytest.raises(KeyError):
        repo.add_message("bob", cid, {"text": "attack"})
    assert repo.delete_conversation("bob", cid) is False
    current = repo.conversation("alice", cid)
    assert current is not None and current["title"] == "Private"


def test_conversation_cursor_is_stable(repo: WorkspaceRepository) -> None:
    for i in range(6):
        repo.create_conversation("owner", {"title": f"Chat {i}"})
    seen: list[str] = []
    cursor = None
    while True:
        page = repo.conversations("owner", limit=2, cursor=cursor)
        seen.extend(item["conversationId"] for item in page["conversations"])
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 6


def test_user_settings_are_namespaced(repo: WorkspaceRepository) -> None:
    repo.save_setting("alice", "chat", {"model": "gpt-4.1"})
    assert repo.setting("alice", "chat")["model"] == "gpt-4.1"
    assert repo.setting("bob", "chat") is None


def test_owner_scoped_references(repo: WorkspaceRepository) -> None:
    project = repo.create_project("alice", "private")
    with repo.database.connect() as db:
        db.execute(
            "INSERT INTO agents(id,owner,name) VALUES ('agent-a','alice','private')"
        )
    for field, ident in (("projectId", project["id"]), ("agent_id", "agent-a")):
        with pytest.raises(KeyError):
            repo.create_conversation("bob", {field: ident})
        convo = repo.create_conversation("bob", {})
        with pytest.raises(KeyError):
            repo.update_conversation(
                "bob", convo["conversationId"], {field: ident}
            )
        assert repo.create_conversation("alice", {field: ident})[field] == ident
    assert repo.project("bob", project["id"]) is None
    assert repo.update_project("bob", project["id"], {"name": "attack"}) is None
    with pytest.raises(ValueError):
        repo.create_project("alice", " ")
    with pytest.raises(ValueError):
        repo.update_project("alice", project["id"], {"name": " "})
    updated = repo.update_project(
        "alice", project["id"], {"name": "new", "color": "red"}
    )
    assert updated is not None and updated["color"] == "red"
    assert repo.project("alice", project["id"]) == updated


def test_literal_search_and_bookmarks(repo: WorkspaceRepository) -> None:
    for text, tags in (("100%_done", ["a%b"]), ("100xxdone", ["axb"])):
        Bookmarks(repo.database).create("owner", {"tag": tags[0]})
        convo = repo.create_conversation(
            "owner", {"title": text, "tags": tags, "pinned": True}
        )
        repo.add_message("owner", convo["conversationId"], {"text": text})
        repo.create_project("owner", text)
    assert len(repo.conversations("owner", search="%_")["conversations"]) == 1
    assert (
        len(
            repo.conversations("owner", tags=["a%b"], pinned=True)[
                "conversations"
            ]
        )
        == 1
    )
    assert (
        len(
            repo.conversations("owner", project_id="unassigned")[
                "conversations"
            ]
        )
        == 2
    )
    assert len(repo.projects("owner", search="%_")["projects"]) == 1
    assert len(repo.search_messages("owner", "%_")) == 1
    assert len(repo.search_messages("owner", "100%_done")) == 1
    assert repo.search_messages("owner", " ") == []
    assert repo.search_messages("other", "%_") == []
    repo.database.fts_enabled = False
    assert len(repo.search_messages("owner", "100%_done")) == 1
    assert len(repo.search_messages("owner", "%_", limit=-1)) == 1


def test_settings_atomic_merge_and_cursor_errors(
    repo: WorkspaceRepository,
) -> None:
    assert repo.merge_setting("alice", "prefs", {"x": 1}, max_bytes=100) == {
        "x": 1
    }
    assert repo.merge_setting("alice", "prefs", {"y": 2}, max_bytes=100) == {
        "x": 1,
        "y": 2,
    }
    with pytest.raises(ValueError):
        repo.merge_setting("alice", "prefs", {"large": "x" * 100}, max_bytes=20)
    assert repo.setting("alice", "prefs") == {"x": 1, "y": 2}
    cid = repo.create_conversation("alice", {"conversationId": "id"})[
        "conversationId"
    ]
    with pytest.raises(ValueError):
        repo.create_conversation("bob", {"conversationId": cid})
    for cursor in ("bad!", "", "a" * 4097):
        with pytest.raises(ValueError):
            repo.messages("alice", cid, cursor=cursor)
        with pytest.raises(ValueError):
            repo.conversations("alice", cursor=cursor)


def test_concurrent_metadata_updates_are_serialized(
    repo: WorkspaceRepository,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    cid = repo.create_conversation("owner", {})["conversationId"]
    barrier = Barrier(4)

    def update(index: int) -> None:
        barrier.wait(timeout=5)
        repo.update_conversation("owner", cid, {f"key-{index}": index})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(update, range(4)))
    current = repo.conversation("owner", cid)
    assert current is not None
    assert [current[f"key-{index}"] for index in range(4)] == list(range(4))


@pytest.mark.parametrize(
    "sort_by", ["title", "createdAt", "updatedAt", "archivedAt"]
)
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_conversation_sort_keyset(repo, monkeypatch, sort_by, direction):
    from workgate_chat.hosted_chat.storage import storage

    timestamps = iter(range(1000000, 8000000, 1000000))
    monkeypatch.setattr(storage, "_now", lambda: next(timestamps))
    ids = []
    for title in ["zeta", "alpha", "Alpha", "beta"]:
        ids.append(
            repo.create_conversation(
                "owner", {"title": title, "isArchived": sort_by == "archivedAt"}
            )["conversationId"]
        )
    repo.create_conversation("other", {"title": "alpha"})
    filters = dict(
        archived=sort_by == "archivedAt",
        sort_by=sort_by,
        sort_direction=direction,
    )
    full = repo.conversations("owner", **filters)["conversations"]
    actual = []
    cursor = None
    while True:
        page = repo.conversations("owner", limit=1, cursor=cursor, **filters)
        actual.extend(page["conversations"])
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert actual == full and len(actual) == 4
    keys = [(v[sort_by].lower(), v["conversationId"]) for v in actual]
    assert keys == sorted(keys, reverse=direction == "desc")
    if sort_by != "title":
        assert [v["conversationId"] for v in actual] == (
            ids if direction == "asc" else ids[::-1]
        )
    first = repo.conversations("owner", limit=1, **filters)["nextCursor"]
    with pytest.raises(ValueError):
        repo.conversations(
            "owner",
            cursor=first,
            sort_by=sort_by,
            archived=filters["archived"],
            sort_direction="asc" if direction == "desc" else "desc",
        )


def test_archive_timestamp_is_stable_and_legacy_fallback(repo, monkeypatch):
    from workgate_chat.hosted_chat.storage import storage

    now = 1000000
    monkeypatch.setattr(storage, "_now", lambda: now)
    cid = repo.create_conversation("owner", {})["conversationId"]
    now += 1000000
    archived = repo.update_conversation("owner", cid, {"isArchived": True})
    assert archived is not None
    stamp = archived["archivedAt"]
    assert stamp == "1970-01-01T00:00:02.000Z"
    now += 1000000
    renamed = repo.update_conversation("owner", cid, {"title": "renamed"})
    assert renamed is not None and renamed["archivedAt"] == stamp
    now += 1000000
    restored = repo.update_conversation("owner", cid, {"isArchived": False})
    assert restored is not None and restored["archivedAt"] is None
    now += 1000000
    archived = repo.update_conversation("owner", cid, {"isArchived": True})
    assert archived is not None and archived["archivedAt"] != stamp
    with repo.database.connect() as db:
        db.execute("UPDATE conversations SET metadata='{}' WHERE id=?", (cid,))
    legacy = repo.conversation("owner", cid)
    assert legacy is not None and legacy["archivedAt"] == archived["archivedAt"]
    now += 1000000
    updated = repo.update_conversation("owner", cid, {"isArchived": True})
    assert updated is not None and updated["archivedAt"] == legacy["archivedAt"]
    assert "_archivedAtUs" not in updated


@pytest.mark.parametrize(
    "options",
    [
        {"sort_by": "unknown"},
        {"sort_direction": "up"},
        {"sort_by": "archivedAt"},
        {"sort_by": "title", "cursor": "not-a-cursor"},
    ],
)
def test_invalid_conversation_sort(repo, options):
    with pytest.raises(ValueError):
        repo.conversations("owner", **options)


@pytest.mark.parametrize(
    "sort_by", ["name", "createdAt", "updatedAt", "lastConversationAt"]
)
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_project_sort_keyset(repo, monkeypatch, sort_by, direction):
    from workgate_chat.hosted_chat.storage import storage

    ticks = iter(range(1000000, 20000000, 1000000))
    monkeypatch.setattr(storage, "_now", lambda: next(ticks))
    projects = [
        repo.create_project("owner", name)
        for name in ["zeta", "alpha", "Alpha", "beta"]
    ]
    repo.create_project("other", "foreign")
    for project in projects[:2][::-1]:
        repo.create_conversation("owner", {"projectId": project["id"]})
    opts = {"sort_by": sort_by, "sort_direction": direction}
    full = repo.projects("owner", **opts)["projects"]
    actual = []
    cursor = None
    while True:
        page = repo.projects("owner", limit=1, cursor=cursor, **opts)
        actual.extend(page["projects"])
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert actual == full and len(actual) == 4
    keys = [((v[sort_by] or v["updatedAt"]).lower(), v["id"]) for v in actual]
    assert keys == sorted(keys, reverse=direction == "desc")
    first = repo.projects("owner", limit=1, **opts)["nextCursor"]
    with pytest.raises(ValueError):
        repo.projects(
            "owner",
            cursor=first,
            sort_by=sort_by,
            sort_direction="desc" if direction == "asc" else "asc",
        )


def test_project_counts_and_atomic_assignment(repo, monkeypatch):
    from workgate_chat.hosted_chat.storage import storage

    ticks = iter(range(1000000, 30000000, 1000000))
    monkeypatch.setattr(storage, "_now", lambda: next(ticks))
    first = repo.create_project("owner", "First")
    second = repo.create_project("owner", "Second")
    foreign = repo.create_project("other", "Private")
    p1, p2 = first["id"], second["id"]
    assert first["conversationCount"] == 0
    assert first["lastConversationAt"] is None
    assert first["lastConversationId"] is None
    a = repo.create_conversation("owner", {"projectId": p1})
    b = repo.create_conversation("owner", {"projectId": p1, "isArchived": True})
    cid, bid = a["conversationId"], b["conversationId"]
    current = repo.project("owner", p1)
    assert current is not None
    assert current["conversationCount"] == 2
    assert current["lastConversationId"] == bid
    assert current["lastConversationAt"] == b["updatedAt"]
    with pytest.raises(KeyError):
        repo.assign_project("owner", cid, foreign["id"])
    with pytest.raises(KeyError):
        repo.assign_project("other", cid, foreign["id"])
    moved = repo.assign_project("owner", cid, p2)
    assert moved["previousProjectId"] == p1
    assert moved["projectId"] == p2
    assert moved["conversation"]["chatProjectId"] == p2
    current = repo.project("owner", p1)
    assert current is not None and current["conversationCount"] == 1
    current = repo.update_project("owner", p2, {"name": "Renamed"})
    assert current is not None and current["conversationCount"] == 1
    assert current["lastConversationId"] == cid
    assert current["lastConversationAt"] == moved["conversation"]["updatedAt"]
    assert repo.assign_project("owner", cid, None)["previousProjectId"] == p2
    current = repo.project("owner", p2)
    assert current is not None and current["conversationCount"] == 0
    assert repo.delete_project("owner", p1)
    archived = repo.conversation("owner", bid)
    assert (
        archived is not None
        and archived["projectId"] is None
        and archived["isArchived"]
    )


def test_invalid_project_sort(repo):
    for kwargs in (
        {"sort_by": "unknown"},
        {"sort_direction": "up"},
        {"sort_by": "name", "cursor": "malformed"},
    ):
        with pytest.raises(ValueError):
            repo.projects("owner", **kwargs)


@pytest.mark.parametrize("fts", [True, False])
def test_search_message_pages(repo, fts):
    if fts and not repo.database.fts_enabled:
        pytest.skip("SQLite FTS unavailable")
    repo.database.fts_enabled = fts
    cid = repo.create_conversation("owner", {"title": "Searchable title"})[
        "conversationId"
    ]
    other = repo.create_conversation("other", {"title": "Private"})[
        "conversationId"
    ]
    for index in range(7):
        repo.add_message(
            "owner", cid, {"messageId": f"s{index}", "text": "literal search"}
        )
    repo.add_message(
        "other", other, {"messageId": "private", "text": "literal search"}
    )
    actual = []
    cursor = None
    while True:
        page = repo.search_message_page(
            "owner", "literal", limit=2, cursor=cursor
        )
        actual.extend(page["messages"])
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert len(actual) == 7
    assert [m["messageId"] for m in actual] == [
        f"s{i}" for i in range(6, -1, -1)
    ]
    assert all(
        m["title"] == "Searchable title" and m["conversationId"] == cid
        for m in actual
    )
    assert repo.search_message_page("owner", "") == {
        "messages": [],
        "nextCursor": None,
    }
    with pytest.raises(ValueError):
        repo.search_message_page("owner", "literal", cursor="bad")
