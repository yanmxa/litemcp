import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

from mcp import types

from litemcp.manager import MCPServerManager
from test_sse_transport import ConfigFileMixin


TIMEOUT = 5
ACTIVE_ERROR = r"(?i)already active|in use"
SURFACES = ("schemas", "tool_call", "agent_sdk_tools", "langchain_tools")


def catalog(name):
    return types.ListToolsResult(tools=[types.Tool(
        name=name,
        description=f"Run {name}",
        inputSchema={"type": "object", "properties": {}},
    )])


@asynccontextmanager
async def tracked_tasks():
    tasks = []

    def start(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    try:
        yield start
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ManagerConcurrencyTests(ConfigFileMixin, unittest.IsolatedAsyncioTestCase):
    def make_manager(self, *names):
        sessions = {
            name: Mock(
                initialize=AsyncMock(),
                list_tools=AsyncMock(return_value=catalog(name)),
                call_tool=AsyncMock(return_value=types.CallToolResult(content=[])),
                closed=Mock(),
            )
            for name in names
        }

        @asynccontextmanager
        async def transport(params):
            yield params.command, object()

        @asynccontextmanager
        async def client(name, _):
            session = sessions[name]
            try:
                yield session
            finally:
                session.closed()

        self.enterContext(patch("litemcp.manager.stdio_client", side_effect=transport))
        self.enterContext(patch("litemcp.manager.ClientSession", side_effect=client))
        config = self.write_config({name: {"command": name} for name in names})
        return MCPServerManager(config, display_tools=False), sessions

    async def test_concurrent_discovery_shares_catalog_across_surfaces(self):
        manager, sessions = self.make_manager("primary", "secondary")
        for first in SURFACES:
            with self.subTest(first=first):
                for session in sessions.values():
                    session.list_tools.reset_mock()
                listing = asyncio.Event()
                release = asyncio.Event()
                primary = sessions["primary"]

                async def blocked_list():
                    listing.set()
                    await release.wait()
                    return primary.list_tools.return_value

                async def request(surface, started):
                    started.set()
                    if surface == "tool_call":
                        return await manager.tool_call("secondary", {})
                    return await getattr(manager, surface)()

                primary.list_tools.side_effect = blocked_list
                async with manager, tracked_tasks() as start:
                    requests = {first: start(request(first, asyncio.Event()))}
                    await asyncio.wait_for(listing.wait(), TIMEOUT)
                    for surface in SURFACES:
                        if surface != first:
                            started = asyncio.Event()
                            requests[surface] = start(request(surface, started))
                            await asyncio.wait_for(started.wait(), TIMEOUT)
                    # All contenders have entered their API while the first list is blocked.
                    primary.list_tools.assert_awaited_once()
                    self.assertTrue(all(not task.done() for task in requests.values()))
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests.values()), TIMEOUT)
                    for surface, result in zip(requests, results):
                        if surface == "tool_call":
                            self.assertIs(result, sessions["secondary"].call_tool.return_value)
                        elif surface == "schemas":
                            self.assertCountEqual(
                                [schema["function"]["name"] for schema in result], sessions
                            )
                        else:
                            self.assertCountEqual([tool.name for tool in result], sessions)
                    for session in sessions.values():
                        session.list_tools.assert_awaited_once()

    async def test_discovery_failure_is_retried(self):
        manager, sessions = self.make_manager("primary", "secondary")
        secondary = sessions["secondary"]
        secondary.list_tools.side_effect = [ValueError("listing failed"), catalog("secondary")]
        async with manager:
            with self.assertRaisesRegex(ValueError, "listing failed"):
                await asyncio.wait_for(manager.schemas(), TIMEOUT)
            self.assertIs(
                await asyncio.wait_for(manager.tool_call("secondary", {}), TIMEOUT),
                secondary.call_tool.return_value,
            )
            self.assertCountEqual(
                [tool.name for tool in await asyncio.wait_for(manager.agent_sdk_tools(), TIMEOUT)],
                sessions,
            )
            self.assertEqual(secondary.list_tools.await_count, 2)

    async def test_tool_calls_overlap_after_discovery(self):
        manager, sessions = self.make_manager("primary")
        session = sessions["primary"]
        entered = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()

        async def invoke(name, arguments):
            entered[arguments["index"]].set()
            await release.wait()
            return session.call_tool.return_value

        session.call_tool.side_effect = invoke
        async with manager, tracked_tasks() as start:
            await asyncio.wait_for(manager.schemas(), TIMEOUT)
            first = start(manager.tool_call("primary", {"index": 0}))
            await asyncio.wait_for(entered[0].wait(), TIMEOUT)
            second = start(manager.tool_call("primary", {"index": 1}))
            await asyncio.wait_for(entered[1].wait(), TIMEOUT)
            self.assertFalse(first.done())
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), TIMEOUT)
            self.assertEqual(session.call_tool.await_count, 2)
            session.list_tools.assert_awaited_once()

    async def assert_live(self, manager, session, name="primary"):
        self.assertIs(
            await asyncio.wait_for(manager.tool_call(name, {}), TIMEOUT),
            session.call_tool.return_value,
        )

    async def assert_entry_rejected(self, manager):
        async def enter():
            async with manager:
                self.fail("Re-entry unexpectedly succeeded")

        with self.assertRaisesRegex(RuntimeError, ACTIVE_ERROR):
            await asyncio.wait_for(enter(), TIMEOUT)

    async def test_nested_entry_preserves_context_and_reopen_refreshes_catalog(self):
        manager, sessions = self.make_manager("primary")
        session = sessions["primary"]
        async with manager:
            await self.assert_live(manager, session)
            with self.assertRaisesRegex(RuntimeError, ACTIVE_ERROR):
                async with manager:
                    self.fail("Nested entry unexpectedly succeeded")
            session.closed.assert_not_called()
            session.initialize.assert_awaited_once()
            await self.assert_live(manager, session)
            session.list_tools.assert_awaited_once()
        session.closed.assert_called_once()

        session.list_tools.return_value = catalog("replacement")
        async with manager:
            await self.assert_live(manager, session, "replacement")
            self.assertIsNone(await asyncio.wait_for(manager.tool_call("primary", {}), TIMEOUT))
        self.assertEqual(session.list_tools.await_count, 2)
        self.assertEqual(session.closed.call_count, 2)

    async def test_concurrent_entry_is_rejected_while_first_entry_connects(self):
        manager, sessions = self.make_manager("primary")
        session = sessions["primary"]
        connecting = asyncio.Event()
        finish_connecting = asyncio.Event()
        active = asyncio.Event()
        finish_context = asyncio.Event()

        async def initialize():
            connecting.set()
            await finish_connecting.wait()

        async def own_context():
            async with manager:
                active.set()
                await finish_context.wait()

        session.initialize.side_effect = initialize
        async with tracked_tasks() as start:
            owner = start(own_context())
            await asyncio.wait_for(connecting.wait(), TIMEOUT)
            await self.assert_entry_rejected(manager)
            session.closed.assert_not_called()
            session.initialize.assert_awaited_once()
            finish_connecting.set()
            await asyncio.wait_for(active.wait(), TIMEOUT)
            await self.assert_live(manager, session)
            finish_context.set()
            await asyncio.wait_for(owner, TIMEOUT)
        session.closed.assert_called_once()
