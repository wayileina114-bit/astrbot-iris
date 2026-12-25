"""Trusted native tool evidence is not reconstructed from remote MCP metadata."""

from mcp.types import CallToolResult
from pydantic import Field

from astrbot.core.source_images import OwnedImage

from .message import ImageSourceReference, SourceReference


class HostToolResult(CallToolResult):
    """Retain program-owned source identities through the original tool executor."""

    content_sources: dict[int, tuple[ImageSourceReference | SourceReference, ...]] = (
        Field(default_factory=dict, exclude=True, repr=False)
    )
    image_resources: dict[int, OwnedImage] = Field(
        default_factory=dict, exclude=True, repr=False
    )
