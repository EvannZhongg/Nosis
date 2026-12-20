import base64
import binascii
import uuid
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..media import image_extension, probe_image_stream
from ..content import ImagePart
from ..files import bind_file
from ..tools import JSONValue, Tool, ToolDefinition, ToolOutput
from ..tools.base import namespaced_tool_name
from ..tools.context import ToolCapabilityFacts, ToolExecutionContext

if TYPE_CHECKING:
    from .manager import McpClientManager


def qualified_tool_name(server_name: str, tool_name: str) -> str:
    return namespaced_tool_name("mcp", server_name, tool_name)


class McpTool(Tool):
    """A remote MCP tool, named and described by its server.

    The manager is injected through the context; the tool itself only retains
    its discovered definition.
    """

    def __init__(
        self,
        server_name: str,
        remote_name: str,
        description: str | None,
        input_schema: dict[str, Any],
    ) -> None:
        self.server_name = server_name
        self.remote_name = remote_name
        self.name = qualified_tool_name(server_name, remote_name)
        self._definition = ToolDefinition(
            name=self.name,
            description=description or f"MCP tool {remote_name}",
            parameters=input_schema,
        )

    def available(self, facts: ToolCapabilityFacts) -> bool:
        return facts.mcp

    def definition(self, facts: ToolCapabilityFacts) -> ToolDefinition:
        return self._definition

    def execute(
        self,
        arguments: dict[str, JSONValue],
        context: ToolExecutionContext,
    ) -> JSONValue | ToolOutput:
        manager: "McpClientManager | None" = context.services.mcp
        if manager is None:
            raise ValueError("this runtime has no MCP client manager")
        result = manager.call_tool(
            self.server_name,
            self.remote_name,
            arguments,
            cancellation=context.invocation.cancellation,
        )
        return _adapt_result_media(result, context)


def _adapt_result_media(
    result: JSONValue,
    context: ToolExecutionContext,
) -> JSONValue | ToolOutput:
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return result
    content: list[JSONValue] = []
    attachments = []
    for item in result["content"]:
        if not isinstance(item, dict) or item.get("type") != "image":
            content.append(item)
            continue
        data = item.get("data")
        mime_type = item.get("mime_type")
        if not isinstance(data, str) or not isinstance(mime_type, str):
            content.append(item)
            continue
        try:
            payload = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("MCP tool returned invalid base64 image data") from error
        try:
            suffix = image_extension(mime_type)
        except KeyError as error:
            raise ValueError(
                f"MCP tool returned unsupported image type: {mime_type}"
            ) from error
        info = probe_image_stream(BytesIO(payload), len(payload))
        relative = Path(".nosis/attachments") / f"mcp-{uuid.uuid4().hex}{suffix}"
        with bind_file(context.services.workspace.path, relative, create_parents=True) as file:
            file.write(payload, replace=False, mode=None)
        stored = relative.as_posix()
        attachments.append(
            ImagePart(
                path=stored,
                mime_type=info.mime_type,
                filename=relative.name,
                size_bytes=info.size_bytes,
            )
        )
        content.append(
            {
                "type": "text",
                "text": f"[Image returned as attachment: {stored}]",
            }
        )
    if not attachments:
        return result
    output = dict(result)
    output["content"] = content
    return ToolOutput(output=output, attachments=tuple(attachments))
