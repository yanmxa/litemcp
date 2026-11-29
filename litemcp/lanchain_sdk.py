from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any, List

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from mcp import ClientSession
from mcp.types import (
    CallToolResult,
    TextContent,
    Tool,
)


# Originally adapted from https://github.com/langchain-ai/langchain-mcp-adapters.
def _convert_call_tool_result(
    call_tool_result: CallToolResult,
) -> tuple[str | list[str], list[Any] | None]:
    text_contents: list[TextContent] = []
    non_text_contents = []
    for content in call_tool_result.content:
        if isinstance(content, TextContent):
            text_contents.append(content)
        else:
            non_text_contents.append(content)

    tool_content: str | list[str] = [content.text for content in text_contents]
    if len(text_contents) == 1:
        tool_content = tool_content[0]

    if call_tool_result.isError:
        raise ToolException(tool_content)

    return tool_content, non_text_contents or None


async def covert_to_langchain_tools(
    tools: List[Tool],
    client_session: ClientSession,
    validators: Mapping[str, Callable[[dict], str | None]],
) -> List[BaseTool]:

    def build_langchain_tool(tool: Tool) -> BaseTool:
        """Wraps a single MCP tool with validator and LangChain-compatible interface."""

        async def invoke_tool(**kwargs: Any):
            validator = validators.get(tool.name)
            if validator is not None and (denial := validator(kwargs)):
                return denial, None
            result = await client_session.call_tool(tool.name, kwargs)
            return _convert_call_tool_result(result)

        return StructuredTool(
            name=tool.name,
            description=tool.description or "",
            args_schema=deepcopy(tool.inputSchema),
            coroutine=invoke_tool,
            response_format="content_and_artifact",
        )

    return [build_langchain_tool(tool) for tool in tools]
