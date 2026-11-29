import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

from agents.run_context import RunContextWrapper
from mcp import types

from litemcp.manager import MCPServerManager
from test_sse_transport import ConfigFileMixin


TOOL = "update_record"
ARGS = {"record_id": "example"}
REMOTE_TEXT = "record updated"
SURFACES = ("tool_call", "agent_sdk_tools", "langchain_tools")


@asynccontextmanager
async def yielding(value):
    yield value


class ToolPolicyTests(ConfigFileMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = self.enterContext(patch("litemcp.manager.stdio_client"))
        self.session_factory = self.enterContext(patch("litemcp.manager.ClientSession"))
        self.sessions = {}
        self.transport.side_effect = lambda params: yielding((params.command, object()))
        self.session_factory.side_effect = lambda command, _: yielding(self.sessions[command])

    def manager(self, **servers):
        configs = {}
        for name, config in servers.items():
            configs[name] = {"command": name, **config}
            self.sessions[name] = Mock(
                initialize=AsyncMock(),
                list_tools=AsyncMock(return_value=types.ListToolsResult(tools=[
                    types.Tool(
                        name=TOOL,
                        description="Update a record",
                        inputSchema={
                            "type": "object",
                            "properties": {"record_id": {"type": "string"}},
                            "required": ["record_id"],
                        },
                    ),
                ])),
                call_tool=AsyncMock(return_value=types.CallToolResult(content=[
                    types.TextContent(type="text", text=REMOTE_TEXT),
                ])),
            )
        return MCPServerManager(self.write_config(configs), display_tools=False)

    async def invocation(self, manager, surface):
        if surface == "tool_call":
            return lambda: manager.tool_call(TOOL, json.dumps(ARGS))
        tools = await getattr(manager, surface)()
        self.assertEqual([tool.name for tool in tools], [TOOL])
        if surface == "agent_sdk_tools":
            context = RunContextWrapper(context=None)
            return lambda: tools[0].on_invoke_tool(context, json.dumps(ARGS))
        # LangChain can mutate the input dictionary while preparing an invocation.
        return lambda: tools[0].ainvoke(ARGS.copy())

    def assert_remote_call(self, session):
        session.call_tool.assert_awaited_once()
        args, kwargs = session.call_tool.await_args
        # Accept either positional or keyword arguments to the MCP client.
        def check_call(name, arguments):
            self.assertEqual(name, TOOL)
            self.assertEqual(arguments, ARGS)

        check_call(*args, **kwargs)

    async def test_confirmation_required_without_validator(self):
        for surface in SURFACES:
            with self.subTest(surface=surface):
                async with self.manager(primary={"requires_confirmation": [TOOL]}) as manager:
                    invoke = await self.invocation(manager, surface)
                    result = await invoke()
                    self.sessions["primary"].call_tool.assert_not_called()
                    self.assertIsInstance(result, str)
                    self.assertIn(TOOL, result)
                    self.assertIn("confirmation", result.lower())

    async def test_late_validator_allows_none_and_empty_string_but_blocks_rejection(self):
        for surface in SURFACES:
            for decision in (None, "", "Rejected by validator"):
                with self.subTest(surface=surface, decision=decision):
                    async with self.manager(primary={"requires_confirmation": [TOOL]}) as manager:
                        invoke = await self.invocation(manager, surface)
                        validator = Mock(return_value=decision)
                        manager.register_validator(TOOL, validator)
                        result = await invoke()
                        validator.assert_called_once_with(ARGS)
                        session = self.sessions["primary"]
                        if decision:
                            session.call_tool.assert_not_called()
                            self.assertEqual(result, decision)
                        else:
                            self.assert_remote_call(session)
                            if surface == "tool_call":
                                self.assertEqual(result, session.call_tool.return_value)
                            else:
                                self.assertIn(REMOTE_TEXT, result)

    async def test_duplicate_exposed_names_raise_with_tool_and_both_servers(self):
        for surface in (*SURFACES, "schemas"):
            with self.subTest(surface=surface):
                with self.assertRaises(ValueError) as raised:
                    async with self.manager(primary={}, secondary={}) as manager:
                        if surface == "tool_call":
                            await manager.tool_call(TOOL, ARGS)
                        else:
                            await getattr(manager, surface)()
                for name in (TOOL, "primary", "secondary"):
                    self.assertIn(name, str(raised.exception))
                for session in self.sessions.values():
                    session.call_tool.assert_not_called()

    async def test_excluded_duplicate_does_not_require_confirmation_on_other_server(self):
        for surface in SURFACES:
            with self.subTest(surface=surface):
                async with self.manager(
                    primary={"exclude_tools": [TOOL], "requires_confirmation": [TOOL]},
                    secondary={},
                ) as manager:
                    invoke = await self.invocation(manager, surface)
                    await invoke()
                    self.sessions["primary"].call_tool.assert_not_called()
                    self.assert_remote_call(self.sessions["secondary"])

    async def test_direct_call_discovers_tool_without_schema_listing(self):
        async with self.manager(primary={}) as manager:
            session = self.sessions["primary"]
            result = await manager.tool_call(TOOL, ARGS)
            self.assertEqual(result, session.call_tool.return_value)
            self.assert_remote_call(session)

    async def test_direct_call_rejects_non_object_json(self):
        async with self.manager(primary={}) as manager:
            for arguments in ('[1]', '"text"', '42', 'true', 'null'):
                with self.subTest(arguments=arguments):
                    with self.assertRaises(ValueError):
                        await manager.tool_call(TOOL, arguments)
            self.sessions["primary"].call_tool.assert_not_called()
