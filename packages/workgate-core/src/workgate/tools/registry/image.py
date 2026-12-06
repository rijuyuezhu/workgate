"""Native MCP image-viewing tool registry."""

from workgate_protocol.schemas.input_models.image import ImagePathArg
from workgate_protocol.schemas.input_models.session import SessionIdArg
from workgate_protocol.schemas.result_models.image import ViewImageOutput

from ..declarative import DeclarativeToolRegistry


class ImageToolRegistry(DeclarativeToolRegistry):
    """Register session-bound native image viewing."""

    name = "image"
    """Registry group name used for tool-surface organization."""


image_tool = ImageToolRegistry.get_tool_decorator()


@image_tool(
    annotations="read_only",
    oauth_scopes=("shell:read",),
)
async def view_image(
    session_id: SessionIdArg,
    path: ImagePathArg,
) -> ViewImageOutput:
    """View a PNG, JPEG, GIF, or WebP file from the execution session workdir as native MCP image content."""
    del session_id, path
    raise RuntimeError("view_image requires control routing")
