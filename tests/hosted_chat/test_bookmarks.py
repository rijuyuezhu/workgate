"""Atomic owner-scoped bookmark catalog and conversation assignment."""

import pytest
from fastapi.testclient import TestClient
from tests.support.hosted_chat_http import runtime_for

from workgate_chat.hosted_chat.storage.bookmarks import (
    BookmarkConflict,
    Bookmarks,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_control.control.http.app import build_http_app


def test_bookmark_owner_and_reference_lifecycle(tmp_path):
    database = SQLiteDatabase(tmp_path)
    bookmarks = Bookmarks(database)
    workspace = WorkspaceRepository(database)
    a = workspace.create_conversation("a", {"title": "A", "pinned": True})[
        "conversationId"
    ]
    b = workspace.create_conversation("b", {"title": "B"})["conversationId"]
    with pytest.raises(KeyError):
        bookmarks.create(
            "a",
            {"tag": "topic", "addToConversation": True, "conversationId": b},
        )
    assert bookmarks.list("a") == []
    first = bookmarks.create(
        "a",
        {
            "tag": " topic ",
            "position": 4,
            "description": "desc",
            "addToConversation": True,
            "conversationId": a,
        },
    )
    bookmarks.create("b", {"tag": "topic"})
    bookmarks.create("a", {"tag": "later", "position": 1})
    assert bookmarks.assign("b", b, ["topic"]) == ["topic"]
    assert bookmarks.assign("a", a, ["topic", "topic", "later"]) == [
        "topic",
        "later",
    ]
    assert [(v["tag"], v["count"]) for v in bookmarks.list("a")] == [
        ("later", 1),
        ("topic", 1),
    ]
    with pytest.raises(BookmarkConflict):
        bookmarks.create("a", {"tag": "topic"})
    with pytest.raises(BookmarkConflict):
        bookmarks.update("a", "topic", {"tag": "later"})
    with pytest.raises(KeyError):
        bookmarks.update("b", "later", {"tag": "x"})
    with pytest.raises(KeyError):
        bookmarks.delete("b", "later")
    with pytest.raises(KeyError):
        bookmarks.assign("a", b, ["topic"])
    with pytest.raises(ValueError):
        workspace.update_conversation("a", a, {"tags": ["unknown"]})
    with pytest.raises(ValueError):
        workspace.create_conversation("a", {"tags": ["unknown"]})
    renamed = bookmarks.update("a", "topic", {"tag": "renamed"})
    assert renamed["_id"] == first["_id"] and renamed["description"] == "desc"
    assert bookmarks.update("a", "renamed", {"position": 0})["position"] == 0
    assert [
        c["conversationId"]
        for c in workspace.conversations("a", tags=["renamed"], pinned=True)[
            "conversations"
        ]
    ] == [a]
    foreign = workspace.conversation("b", b)
    assert foreign is not None and foreign["tags"] == ["topic"]
    assert bookmarks.delete("a", "renamed")["tag"] == "renamed"
    updated = workspace.conversation("a", a)
    assert updated is not None and updated["tags"] == ["later"]
    assert updated["pinned"]
    assert bookmarks.assign("a", a, []) == []
    assert bookmarks.list("a")[0]["count"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"tag": " "},
        {"tag": "a" * 129},
        {"tag": "a", "description": 1},
        {"tag": "a", "position": True},
        {"tag": "a", "position": -1},
        {"tag": "a", "addToConversation": "yes"},
        {"tag": "a", "addToConversation": True},
    ],
)
def test_invalid_bookmark(tmp_path, payload):
    bookmarks = Bookmarks(SQLiteDatabase(tmp_path))
    with pytest.raises(ValueError):
        bookmarks.create("owner", payload)
    assert bookmarks.list("owner") == []


def test_bookmark_http(tmp_path):
    runtime = runtime_for(tmp_path)
    root = "/api/ui/chat"
    with TestClient(build_http_app(runtime=runtime)) as client:
        cid = client.post(root + "/conversations", json={"title": "A"}).json()[
            "conversationId"
        ]
        tags = root + "/tags"
        assert client.get(tags).json() == []
        assert client.post(tags, json=[]).status_code == 400
        assert (
            client.post(
                tags,
                json={
                    "tag": "topic",
                    "addToConversation": True,
                    "conversationId": cid,
                },
            ).status_code
            == 201
        )
        assert client.post(tags, json={"tag": "topic"}).status_code == 409
        assert client.get(tags + "/list").json()[0]["count"] == 1
        assert (
            client.put(
                tags + "/convo/" + cid, json={"tags": ["bad"]}
            ).status_code
            == 400
        )
        assert client.put(tags + "/convo/" + cid, json=[]).status_code == 400
        assert client.put(
            tags + "/convo/" + cid, json={"tags": ["topic"]}
        ).json() == ["topic"]
        assert client.put(tags + "/topic", json=[]).status_code == 400
        assert (
            client.put(tags + "/topic", json={"tag": "new"}).json()["tag"]
            == "new"
        )
        assert client.get(root + "/conversations/" + cid).json()["tags"] == [
            "new"
        ]
        assert client.delete(tags + "/new").status_code == 200
        assert client.delete(tags + "/new").status_code == 404
        assert client.get(root + "/conversations/" + cid).json()["tags"] == []
