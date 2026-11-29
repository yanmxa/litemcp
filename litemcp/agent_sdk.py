import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any, Dict, List

from agents.run_context import RunContextWrapper
from agents.tool import FunctionTool
from mcp import ClientSession, Tool, types


async def covert_to_agent_sdk_tools(
    tools: List[Tool],
    client_session: ClientSession,
    validators: Mapping[str, Callable[[dict], str | None]],
) -> List[FunctionTool]:
    async def on_invoke_tool(
        ctx: RunContextWrapper[Any], parameters: str, tool_name: str
    ) -> str:
        """Handles tool invocation with JSON parsing."""
        params = json.loads(parameters) if isinstance(parameters, str) else parameters
        if not isinstance(params, dict):
            raise ValueError("Tool arguments must be a JSON object")
        validator = validators.get(tool_name)
        if validator is not None and (denial := validator(params)):
            return denial
        result: types.CallToolResult = await client_session.call_tool(tool_name, params)

        if result.isError:
            return "\n".join(
                content.text
                for content in result.content
                if isinstance(content, types.TextContent)
            ) or str(result)
        return str(result)

    return [
        FunctionTool(
            name=tool.name,
            description=tool.description or "",
            params_json_schema=deepcopy(tool.inputSchema),
            on_invoke_tool=lambda ctx, params, tool_name=tool.name: on_invoke_tool(
                ctx, params, tool_name
            ),
            strict_json_schema=False,
        )
        for tool in tools
    ]


async def covert_to_openai_tool_schemas(
    tools: List[Tool],
    client_session: ClientSession,
    validators: Mapping[str, Callable[[dict], str | None]],
) -> List[Dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": deepcopy(tool.inputSchema),
            },
        }
        for tool in tools
    ]
