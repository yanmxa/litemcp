from collections import ChainMap
from collections.abc import Mapping
from typing import Callable, Optional

from agents.tool import FunctionTool
from mcp import ClientSession, StdioServerParameters, types
from pydantic import BaseModel, ConfigDict, Field

from litemcp.agent_sdk import covert_to_agent_sdk_tools

ToolValidator = Callable[[dict], str | None]


def _confirmation_required(tool_name: str) -> ToolValidator:
    return lambda _: f"Tool {tool_name!r} requires confirmation; register a validator before calling it."


class MCPServer(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    server_params: StdioServerParameters | str
    exclude_tools: list[str] = Field(default_factory=list)
    client_session: Optional[ClientSession] = None
    supported_tools: set[str] = Field(default_factory=set)
    requires_confirmation: list[str] = Field(default_factory=list)

    async def tools(self) -> list[types.Tool]:
        if self.client_session is None:
            raise RuntimeError(f"MCP server {self.name!r} is not connected")
        tools_result = await self.client_session.list_tools()
        tools = [
            tool for tool in tools_result.tools if tool.name not in self.exclude_tools
        ]
        self.supported_tools = {tool.name for tool in tools}
        return tools

    def validators_for(
        self, validators: dict[str, ToolValidator]
    ) -> Mapping[str, ToolValidator]:
        defaults = {
            name: _confirmation_required(name) for name in self.requires_confirmation
        }
        return ChainMap(validators, defaults)

    async def function_tools(
        self, tool_validators: dict[str, ToolValidator]
    ) -> list[FunctionTool]:
        """Convert MCP tools into Agent SDK tools."""
        tools = await self.tools()
        return await covert_to_agent_sdk_tools(
            tools, self.client_session, validators=self.validators_for(tool_validators)
        )
