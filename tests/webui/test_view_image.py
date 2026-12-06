import base64
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent
from tests.support.paired import build_paired_control_harness
from tests.support.responses import mcp_structured
from tests.support.sessions import build_tool_session_store

import workgate_executor.executor.image as image_ops
from workgate_control.control.mcp.app import build_mcp
from workgate_core.config.executor import (
    ExecutorConfig,
    resolve_executor_config,
)
from workgate_core.config.settings import (
    Settings,
    clear_settings_cache,
    get_settings,
)
from workgate_core.utils.image_types import detect_image_type
from workgate_executor.executor.tool_session.store import ToolSessionStore

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lP7LAAAAAElFTkSuQmCC"
)


def _executor(
    tmp_path: Path, *, max_bytes: int | None = None
) -> tuple[ExecutorConfig, ToolSessionStore, str]:
    settings = Settings(
        default_workdir=tmp_path,
        state_dir=tmp_path / ".state",
        agent_bridge_enabled=False,
        max_view_image_bytes=(
            20 * 1024 * 1024 if max_bytes is None else max_bytes
        ),
    )
    config = resolve_executor_config(settings)
    config.default_workdir.mkdir(parents=True, exist_ok=True)
    store = build_tool_session_store(settings)
    session_id = "sess_0000000000000000000001"
    store.create_session(session_id=session_id, workdir=config.default_workdir)
    return config, store, session_id


def test_detect_image_type_supports_common_web_formats():
    assert detect_image_type(PNG_BYTES[:16]) == ("png", "image/png")
    assert detect_image_type(b"\xff\xd8\xff\xe0rest") == (
        "jpeg",
        "image/jpeg",
    )
    assert detect_image_type(b"GIF89a-rest") == ("gif", "image/gif")
    assert detect_image_type(b"RIFF1234WEBPrest") == (
        "webp",
        "image/webp",
    )
    with pytest.raises(ValueError, match="Unsupported image format"):
        detect_image_type(b"plain text")


@pytest.mark.asyncio
async def test_executor_image_is_session_bound_and_bounded(tmp_path: Path):
    config, store, session_id = _executor(tmp_path)
    image_path = config.default_workdir / "pixel.png"
    image_path.write_bytes(PNG_BYTES)

    session, image = await image_ops.read_image_execute(
        config, store, "pixel.png", session_id
    )

    assert session.session_id == session_id
    assert image.data == PNG_BYTES
    assert image.mime_type == "image/png"
    assert image.size == len(PNG_BYTES)
    assert image.path == "pixel.png"

    outside = config.default_workdir.parent / "outside.png"
    outside.write_bytes(PNG_BYTES)
    _, outside_image = await image_ops.read_image_execute(
        config, store, "../outside.png", session_id
    )
    assert outside_image.path == outside.as_posix()
    assert outside_image.data == PNG_BYTES


@pytest.mark.asyncio
async def test_executor_image_rejects_empty_oversized_and_unsupported(
    tmp_path: Path,
):
    config, store, session_id = _executor(
        tmp_path, max_bytes=len(PNG_BYTES) - 1
    )
    (config.default_workdir / "large.png").write_bytes(PNG_BYTES)
    (config.default_workdir / "empty.png").write_bytes(b"")
    (config.default_workdir / "fake.png").write_bytes(b"not an image")

    with pytest.raises(ValueError, match="max is"):
        await image_ops.read_image_execute(
            config, store, "large.png", session_id
        )

    config = replace(config, max_view_image_bytes=1024)
    with pytest.raises(ValueError, match="empty"):
        await image_ops.read_image_execute(
            config, store, "empty.png", session_id
        )
    with pytest.raises(ValueError, match="Unsupported image format"):
        await image_ops.read_image_execute(
            config, store, "fake.png", session_id
        )


@pytest.mark.asyncio
async def test_executor_view_image_returns_native_mcp_content(tmp_path: Path):
    config, store, session_id = _executor(tmp_path)
    (config.default_workdir / "pixel.png").write_bytes(PNG_BYTES)

    result = await image_ops.view_image_execute(
        config, store, "pixel.png", session_id
    )

    assert isinstance(result.content[0], ImageContent)
    assert base64.b64decode(result.content[0].data) == PNG_BYTES
    assert isinstance(result.content[1], TextContent)
    assert result.structured_content == {
        "session_id": session_id,
        "path": "pixel.png",
        "mime_type": "image/png",
        "bytes": len(PNG_BYTES),
    }


@pytest.mark.asyncio
async def test_view_image_tool_returns_native_mcp_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("WORKGATE_AGENT_BRIDGE_ENABLED", "false")
    clear_settings_cache()
    (tmp_path / "pixel.png").write_bytes(PNG_BYTES)
    mcp = build_mcp(
        runtime=build_paired_control_harness(get_settings()).control
    )
    session_id = mcp_structured(
        await mcp.call_tool("session_start", {"workdir": "."})
    )["session_id"]
    tools = {tool.name: tool for tool in await mcp.list_tools()}

    assert "view_image" in tools
    assert set(tools["view_image"].input_schema["required"]) == {
        "session_id",
        "path",
    }
    response = cast(
        CallToolResult,
        await mcp.call_tool(
            "view_image", {"session_id": session_id, "path": "pixel.png"}
        ),
    )
    assert isinstance(response.content[0], ImageContent)
    assert base64.b64decode(response.content[0].data) == PNG_BYTES
    assert response.structured_content == {
        "session_id": session_id,
        "path": "pixel.png",
        "mime_type": "image/png",
        "bytes": len(PNG_BYTES),
    }
