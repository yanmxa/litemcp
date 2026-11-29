import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from mcp import StdioServerParameters, types

from litemcp.config import AppConfig, ServerConfig
from litemcp.manager import MCPServerManager


SSE_URL = "http://127.0.0.1:8000/sse"
STDIO_CONFIG = {"command": "node", "args": ["server.js"], "env": {"LITEMCP_TEST_MODE": "1"}}


class ConfigFileMixin:
    def write_config(self, servers):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "mcp-config.json"
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        return str(path)


class ServerConfigTests(ConfigFileMixin, unittest.TestCase):
    def test_load_url_only_server(self):
        path = self.write_config({"puppeteer": {"url": SSE_URL}})
        server = AppConfig.load(path).get_enabled_servers()["puppeteer"]
        self.assertEqual(server.url, SSE_URL)
        self.assertIsNone(server.command)

    def test_reject_invalid_transport_configs(self):
        invalid_configs = (
            {},
            {"command": None, "url": None},
            {"command": "node", "url": SSE_URL},
            {"command": ""},
            {"url": ""},
            {"command": 123},
            {"url": [SSE_URL]},
            {"url": "/sse"},
            {"url": "file:///tmp/sse"},
            {"command": "node", "enabled": "false"},
            {"command": "node", "requires_confirmation": "run_command"},
        )
        for config in invalid_configs:
            with self.subTest(config=config, entry_point="ServerConfig"):
                with self.assertRaises(ValueError):
                    ServerConfig.from_dict(config)
            with self.subTest(config=config, entry_point="AppConfig"):
                path = self.write_config({"broken-server": config})
                with self.assertRaisesRegex(ValueError, "broken-server"):
                    AppConfig.load(path)


class ManagerTransportTests(ConfigFileMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.stdio_streams = (object(), object())
        self.sse_streams = (object(), object())
        self.stdio_client = self.enterContext(patch("litemcp.manager.stdio_client"))
        self.sse_client = self.enterContext(
            patch("litemcp.manager.sse_client", create=True)
        )
        self.session_factory = self.enterContext(patch("litemcp.manager.ClientSession"))
        self.stdio_client.return_value = self.async_context("stdio transport", self.stdio_streams)
        self.sse_client.return_value = self.async_context("sse transport", self.sse_streams)
        self.sessions = {
            self.stdio_streams: self.mock_session("stdio", "local_tool"),
            self.sse_streams: self.mock_session("sse", "browser_tool"),
        }
        self.session_factory.side_effect = lambda read, write: self.sessions[(read, write)][1]

    @asynccontextmanager
    async def async_context(self, name, value):
        self.events.append(f"enter {name}")
        try:
            yield value
        finally:
            self.events.append(f"exit {name}")

    def mock_session(self, transport, tool_name):
        session = Mock()
        session.initialize = AsyncMock(
            side_effect=lambda: self.events.append(f"initialize {transport}")
        )
        session.list_tools = AsyncMock(
            return_value=types.ListToolsResult(
                tools=[types.Tool(name=tool_name, inputSchema={"type": "object"})]
            )
        )
        session.call_tool = AsyncMock(
            return_value=types.CallToolResult(
                content=[types.TextContent(type="text", text=f"{transport} result")]
            )
        )
        return session, self.async_context(f"{transport} session", session)

    def mixed_config(self):
        return self.write_config({"local": STDIO_CONFIG, "puppeteer": {"url": SSE_URL}})

    async def test_url_only_config_connects_without_stdio(self):
        path = self.write_config({"puppeteer": {"url": SSE_URL}})
        async with MCPServerManager(path, display_tools=False) as manager:
            self.assertEqual([server.name for server in manager.servers], ["puppeteer"])
            self.sse_client.assert_called_once_with(SSE_URL)
            self.stdio_client.assert_not_called()
            self.session_factory.assert_called_once_with(*self.sse_streams)
            session, _ = self.sessions[self.sse_streams]
            session.initialize.assert_awaited_once()

    async def test_stdio_only_passes_explicit_environment_to_sdk(self):
        path = self.write_config({"local": STDIO_CONFIG})
        with patch.dict(os.environ, {"LITEMCP_TEST_MODE": "other", "LITEMCP_TEST_SECRET": "dummy"}):
            async with MCPServerManager(path, display_tools=False):
                (params,) = self.stdio_client.call_args.args
                self.assertEqual(params.env, STDIO_CONFIG["env"])

    async def test_mixed_transports_list_and_invoke_tools(self):
        async with MCPServerManager(self.mixed_config(), display_tools=False) as manager:
            self.sse_client.assert_called_once_with(SSE_URL)
            self.stdio_client.assert_called_once()
            (params,) = self.stdio_client.call_args.args
            self.assertIsInstance(params, StdioServerParameters)
            self.assertEqual(params.command, STDIO_CONFIG["command"])
            self.assertEqual(params.args, STDIO_CONFIG["args"])
            self.assertEqual(params.env["LITEMCP_TEST_MODE"], "1")
            servers = {server.name: server for server in manager.servers}
            self.assertEqual(servers["puppeteer"].server_params, SSE_URL)
            self.assertEqual(servers["local"].server_params, params)

            schemas = await manager.schemas()
            self.assertCountEqual(
                [schema["function"]["name"] for schema in schemas],
                ["local_tool", "browser_tool"],
            )
            for streams, tool in ((self.stdio_streams, "local_tool"), (self.sse_streams, "browser_tool")):
                session, _ = self.sessions[streams]
                session.initialize.assert_awaited_once()
                session.list_tools.assert_awaited_once()
                arguments = {"query": "example"}
                result = await manager.tool_call(tool, arguments)
                self.assertEqual(result, session.call_tool.return_value)
                session.call_tool.assert_awaited_once_with(tool, arguments=arguments)

        self.assertEqual(
            self.events,
            [
                "enter stdio transport", "enter stdio session", "initialize stdio",
                "enter sse transport", "enter sse session", "initialize sse",
                "exit sse session", "exit sse transport",
                "exit stdio session", "exit stdio transport",
            ],
        )

    async def test_initialize_failure_unwinds_current_and_previous_connections(self):
        sse_session, _ = self.sessions[self.sse_streams]
        failure = RuntimeError("SSE initialize failed")
        sse_session.initialize.side_effect = failure
        with self.assertRaises(RuntimeError) as raised:
            async with MCPServerManager(self.mixed_config(), display_tools=False):
                self.fail("The manager entered despite initialization failure")

        self.assertIs(raised.exception, failure)
        sse_session.initialize.assert_awaited_once()
        self.assertEqual(
            self.events,
            [
                "enter stdio transport", "enter stdio session", "initialize stdio",
                "enter sse transport", "enter sse session",
                "exit sse session", "exit sse transport",
                "exit stdio session", "exit stdio transport",
            ],
        )
