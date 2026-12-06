"""Tests for native tool image projection (#453) and steer_media/attachment compat (#454)."""

import base64
import json
from pathlib import Path

import pytest

from workgate_chat.hosted_chat.generations.generations import GenerationStore
from workgate_chat.hosted_chat.graph.steer_media import (
    attachment_reference,
    encode_steer_media,
    stamp_model_messages,
    without_attachment_images,
)
from workgate_chat.hosted_chat.providers.provider_common import (
    UnsupportedImageInput,
    check_image_response,
    image_input_rejected,
)
from workgate_chat.hosted_chat.storage.database import SQLiteDatabase
from workgate_chat.hosted_chat.storage.storage import WorkspaceRepository
from workgate_chat.hosted_chat.tools.mcp_projection import (
    mcp_tool_history_message,
    project_artifact_messages,
)

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_native_tool_image_projection_and_media_budget() -> None:
    payload = json.dumps(
        {
            "content": [
                {"type": "text", "text": "Captured window"},
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": base64.b64encode(_TINY_PNG).decode("ascii"),
                },
            ],
            "structuredContent": {"window_id": "w1"},
        }
    )
    msg = mcp_tool_history_message("c1", "view_image", payload, "openai")
    assert "artifact" in msg
    assert "window_id" in msg["content"]
    projected = project_artifact_messages(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "view_image", "arguments": "{}"},
                    }
                ],
            },
            msg,
        ],
        "openai",
    )
    assert any(
        m.get("role") == "user"
        and isinstance(m.get("content"), list)
        and any(b.get("type") == "image_url" for b in m["content"])
        for m in projected
    )


def test_image_input_rejection_detection_and_response() -> None:
    assert (
        image_input_rejected("This text-only model supports only text input")
        is True
    )
    assert image_input_rejected("image_url is not allowed for model") is True
    assert image_input_rejected("rate limit exceeded") is False


@pytest.mark.asyncio
async def test_check_image_response_raises_unsupported() -> None:
    import httpx

    req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    resp = httpx.Response(
        400,
        content=b"This text-only model does not support image_url",
        request=req,
    )
    with pytest.raises(UnsupportedImageInput):
        await check_image_response(resp)


@pytest.mark.asyncio
async def test_steer_media_encoding_stamping_and_fallback(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    att_dir = tmp_path / "attachments"
    att_dir.mkdir(parents=True)
    img_path = att_dir / "shot.png"
    img_path.write_bytes(_TINY_PNG)

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO attachments(id,owner,name,path,content_type,created_at) VALUES(?,?,?,?,?,?)",
            (
                "file-1",
                "alice",
                "shot.png",
                str(img_path.resolve()),
                "image/png",
                1,
            ),
        )

    ref = attachment_reference(str(img_path), "shot.png", "image/png")
    assert ref.startswith("[image](<")

    blocks = await encode_steer_media(
        db, "alice", {"text": "", "files": [{"file_id": "file-1"}]}, tmp_path
    )
    assert any(b.get("type") == "image_url" for b in blocks)

    stamped = await stamp_model_messages(
        db,
        "alice",
        [
            {
                "role": "user",
                "source": "attachment",
                "content": "See attached",
                "files": [{"file_id": "file-1"}],
            }
        ],
        tmp_path,
    )
    assert stamped[0]["attachmentImageIndices"] == [1]

    stripped, changed = without_attachment_images(stamped)
    assert changed is True
    assert stripped[0]["content"] == "See attached"


def test_attachment_only_generation_rejects_empty_without_files(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    repo = WorkspaceRepository(db)
    cid = repo.create_conversation("alice", {})["conversationId"]
    store = GenerationStore(db)
    with pytest.raises(
        ValueError, match="non-empty text message or attachment"
    ):
        store.begin(
            "alice", {"conversationId": cid, "text": "   ", "model": "m"}
        )


@pytest.mark.asyncio
async def test_steer_media_formats_text_pdf_and_error_fallbacks(
    tmp_path: Path,
) -> None:
    db = SQLiteDatabase(tmp_path / "chat.sqlite")
    att_dir = tmp_path / "attachments"
    att_dir.mkdir(parents=True)

    jpg_path = att_dir / "photo.jpg"
    jpg_path.write_bytes(b"\xff\xd8\xff\xe0jpegdata")
    gif_path = att_dir / "anim.gif"
    gif_path.write_bytes(b"GIF89a123456")
    webp_path = att_dir / "pic.webp"
    webp_path.write_bytes(b"RIFF1234WEBPdata")
    pdf_path = att_dir / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\nhello")
    txt_path = att_dir / "notes.txt"
    txt_path.write_text("hello world", encoding="utf-8")
    bin_path = att_dir / "blob.bin"
    bin_path.write_bytes(b"abc\x00def")
    outside_path = tmp_path / "escape.txt"
    outside_path.write_text("secret", encoding="utf-8")

    rows = [
        ("f-jpg", "photo.jpg", str(jpg_path.resolve()), "image/jpeg"),
        ("f-gif", "anim.gif", str(gif_path.resolve()), "image/gif"),
        ("f-webp", "pic.webp", str(webp_path.resolve()), "image/webp"),
        ("f-pdf", "doc.pdf", str(pdf_path.resolve()), "application/pdf"),
        ("f-txt", "notes.txt", str(txt_path.resolve()), "text/plain"),
        (
            "f-bin",
            "blob.bin",
            str(bin_path.resolve()),
            "application/octet-stream",
        ),
        ("f-out", "escape.txt", str(outside_path.resolve()), "text/plain"),
    ]
    with db.connect() as conn:
        for fid, name, fpath, mime in rows:
            conn.execute(
                "INSERT INTO attachments(id,owner,name,path,content_type,created_at) VALUES(?,?,?,?,?,?)",
                (fid, "alice", name, fpath, mime, 1),
            )

    stamped = await stamp_model_messages(
        db,
        "alice",
        [
            {
                "role": "user",
                "source": "steer",
                "content": "Check these",
                "files": [
                    {"file_id": 123},
                    {"file_id": "missing"},
                    {"file_id": "f-jpg"},
                    {"file_id": "f-gif"},
                    {"file_id": "f-webp"},
                    {"file_id": "f-pdf"},
                    {"file_id": "f-txt"},
                    {"file_id": "f-bin"},
                    {"file_id": "f-out"},
                ],
            },
            {
                "role": "user",
                "source": "attachment",
                "content": "Only non-image",
                "files": [
                    {"file_id": "missing"},
                    {"file_id": "f-txt"},
                    {"file_id": "f-out"},
                ],
            },
            {"role": "assistant", "content": "ok"},
        ],
        tmp_path,
    )
    steer_content = stamped[0]["content"]
    assert any(b.get("type") == "image_url" for b in steer_content)
    assert any(b.get("type") == "file" for b in steer_content)
    assert any(
        "Attachment notes.txt" in b.get("text", "") for b in steer_content
    )
    assert any("cannot be inlined" in b.get("text", "") for b in steer_content)

    stripped, changed = without_attachment_images(stamped)
    assert changed is True
    assert not any(
        b.get("type") == "image_url"
        for b in stripped[0]["content"]
        if isinstance(b, dict)
    )

    empty_blocks = await encode_steer_media(
        db, "alice", {"text": "", "files": [{"file_id": "missing"}]}, tmp_path
    )
    assert empty_blocks == [
        {"type": "text", "text": "Attachment is no longer available."}
    ]
