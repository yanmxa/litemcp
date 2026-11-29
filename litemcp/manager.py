import asyncio
import json
from contextlib import AsyncExitStack
from os import PathLike
from typing import Any

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from rich.console import Console
from rich.table import Table
from rich.text import Text

from litemcp.agent_sdk import covert_to_agent_sdk_tools, covert_to_openai_tool_schemas
from litemcp.config import AppConfig
from litemcp.lanchain_sdk import covert_to_langchain_tools
from litemcp.server import MCPServer, ToolValidator


class MCPServerManager:
    def __init__(
        self,
        config_path: str | PathLike[str],
        includes: list[str] | None = None,
        display_tools: bool = True,
    ):
        """Connect to all enabled servers, or to the servers named in includes."""
        self.servers: list[MCPServer] = []
        self.exit_stack = AsyncExitStack()
        self.config_path = config_path
        self.includes = includes
        self.tool_validators: dict[str, ToolValidator] = {}
        self.display_tools = display_tools
        self._owner: asyncio.Task[Any] | None = None
        self._discovery_lock: asyncio.Lock | None = None
        self._tool_groups: list[tuple[MCPServer, list[types.Tool]]] | None = None
        self._tool_routes: dict[str, MCPServer] = {}

    async def __aenter__(self):
        if self._owner is not None:
            raise RuntimeError("MCPServerManager is already active")
        self._owner = asyncio.current_task()
        try:
            async with self.exit_stack:
                await self._connect_to_server(self.config_path)
                self._discovery_lock = asyncio.Lock()
                if self.display_tools:
                    await self._display_available_tools()
                self.exit_stack = self.exit_stack.pop_all()
        except BaseException:
            self._clear_connections()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._owner is None or self._owner is not asyncio.current_task():
            raise RuntimeError("MCPServerManager must exit in the task that entered it")
        self._discovery_lock = None
        try:
            await self.exit_stack.__aexit__(exc_type, exc, tb)
        finally:
            self._clear_connections()

    def _clear_connections(self):
        for server in self.servers:
            server.client_session = None
        self.servers.clear()
        self._tool_groups = None
        self._tool_routes.clear()
        self._discovery_lock = None
        self._owner = None

    def register_validator(self, tool_name: str, tool_validator: ToolValidator):
        """
        Registers a validator function for a given tool.

        - `tool_name`: Name of the tool requiring validation.
        - `tool_validator`: Return None or an empty string to approve the call,
          or a non-empty string to block it and provide an alternative result.
        """
        self.tool_validators[tool_name] = tool_validator

    async def _discover_tools(self) -> list[tuple[MCPServer, list[types.Tool]]]:
        lock = self._discovery_lock
        if lock is None:
            raise RuntimeError("MCPServerManager is not connected")
        if self._tool_groups is not None:
            return self._tool_groups

        async with lock:
            if lock is not self._discovery_lock:
                raise RuntimeError("MCPServerManager disconnected during tool discovery")
            if self._tool_groups is None:
                groups, routes = await self._list_tools()
                if lock is not self._discovery_lock:
                    raise RuntimeError("MCPServerManager disconnected during tool discovery")
                self._tool_groups = groups
                self._tool_routes = routes
            return self._tool_groups

    async def _list_tools(self):
        groups = []
        routes: dict[str, MCPServer] = {}
        for server in list(self.servers):
            tools = await server.tools()
            for tool in tools:
                if tool.name in routes:
                    raise ValueError(
                        f"Duplicate MCP tool name {tool.name!r} from servers "
                        f"{routes[tool.name].name!r} and {server.name!r}; "
                        "exclude one of the tools before using either."
                    )
                routes[tool.name] = server
            groups.append((server, tools))
        return groups, routes

    async def agent_sdk_tools(self):
        """Aggregates function tools from all server sessions sequentially."""
        function_tools = []
        for server, tools in await self._discover_tools():
            function_tools.extend(
                await covert_to_agent_sdk_tools(
                    tools,
                    server.client_session,
                    validators=server.validators_for(self.tool_validators),
                )
            )
        return function_tools

    async def langchain_tools(self):
        function_tools = []
        for server, tools in await self._discover_tools():
            function_tools.extend(
                await covert_to_langchain_tools(
                    tools,
                    server.client_session,
                    validators=server.validators_for(self.tool_validators),
                )
            )
        return function_tools

    async def schemas(self) -> list[dict]:
        """Collect OpenAI-compatible tool schemas from all MCP servers."""
        openai_tool_schemas = []
        for server, tools in await self._discover_tools():
            openai_tool_schemas.extend(
                await covert_to_openai_tool_schemas(
                    tools, server.client_session, validators=self.tool_validators
                )
            )
        return openai_tool_schemas

    async def tool_call(
        self, tool_name: str, tool_args: dict[str, Any] | str
    ) -> types.CallToolResult | str | None:
        """Return the MCP result, a validator denial message, or None for unknown tools."""
        if isinstance(tool_args, str):
            tool_args = json.loads(tool_args)
        if not isinstance(tool_args, dict):
            raise ValueError("Tool arguments must be a JSON object")

        await self._discover_tools()
        server = self._tool_routes.get(tool_name)
        if server is None or server.client_session is None:
            return None

        validator = server.validators_for(self.tool_validators).get(tool_name)
        if validator is not None and (result := validator(tool_args)):
            return result
        return await server.client_session.call_tool(tool_name, arguments=tool_args)

    async def _connect_to_server(self, mcp_server_config: str | PathLike[str]):
        """Connects to an MCP server and initializes session kits."""
        if not mcp_server_config:
            raise ValueError("Server config not set")

        app_config = AppConfig.load(mcp_server_config)

        self.servers = []
        for name, config in app_config.get_enabled_servers().items():
            if self.includes and name not in self.includes:
                continue
            server = MCPServer(
                name=name,
                server_params=(
                    config.url
                    if config.url is not None
                    else StdioServerParameters(
                        command=config.command,
                        args=config.args or [],
                        env=config.env or None,
                    )
                ),
                exclude_tools=config.exclude_tools or [],
                requires_confirmation=config.requires_confirmation or [],
            )
            await self._initialize_session(server)  # Await one by one
            self.servers.append(server)

    async def _initialize_session(self, mcp_server: MCPServer):
        """Initialize a session kit for a given MCP server configuration."""
        params = mcp_server.server_params
        transport = (
            sse_client(params) if isinstance(params, str) else stdio_client(params)
        )
        read, write = await self.exit_stack.enter_async_context(transport)
        client_session: ClientSession = await self.exit_stack.enter_async_context(
            ClientSession(read, write)
        )
        await client_session.initialize()
        mcp_server.client_session = client_session

    async def _display_available_tools(self):
        """Display discovered tools without interpreting server text as Rich markup."""
        console = Console()
        table = Table(title="Available MCP Server Tools")

        table.add_column("Server", style="cyan")
        table.add_column("Tool Name", style="cyan")
        table.add_column("Description", style="green")

        for server, tools in await self._discover_tools():
            for tool in tools:
                table.add_row(
                    Text(server.name), Text(tool.name), Text(tool.description or "")
                )

        console.print(table)
