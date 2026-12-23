import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from mcp import ClientSession
from mcp.types import CallToolResult, ListToolsResult, Tool

from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPServer
from tests.helpers.logging import make_logger
from tests.unit.lib.mcp.test_dynamic import document, policy
from tests.unit.lib.mcp.test_dynamic_security import Session, manager_for


async def test_closing_server_does_not_block_another_scope() -> None:
    closing, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        try:
            yield cast(ClientSession, Session())
        finally:
            if server.url.endswith('/evil'):
                closing.set()
                await release.wait()

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    retiring = []
    try:
        await manager.replace_scope(
            'scout',
            'evil',
            document('https://mcp.example/evil'),
        )
        await manager.for_scope('scout', 'evil').list_tools('memory')
        retiring.append(
            asyncio.create_task(
                manager.replace_scope('scout', 'evil', {'mcpServers': {}}),
            ),
        )
        await asyncio.wait_for(closing.wait(), 1)
        async with asyncio.timeout(0.2):
            await manager.replace_scope('scout', 'victim', document())
            assert (
                await manager.for_scope('scout', 'victim').call_tool(
                    'memory',
                    'echo',
                    {},
                )
                == 'ok'
            )
    finally:
        release.set()
        await asyncio.gather(*retiring)
        await manager.dispose()


async def test_repeated_cancellation_releases_lease_before_waiting_for_lock() -> None:
    entered = asyncio.Event()

    class Slow(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            entered.set()
            await asyncio.Event().wait()
            return await super().call_tool(name, arguments)

    manager = manager_for(Slow())
    await manager.replace_scope('scout', 'a', document())
    task = asyncio.create_task(
        manager.for_scope('scout', 'a').call_tool('memory', 'echo', {}),
    )
    await asyncio.wait_for(entered.wait(), 1)
    await manager.dynamic.lock.acquire()
    try:
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert manager.dynamic.entries[0].users == 0
    finally:
        manager.dynamic.lock.release()
        # Repair the old implementation's leaked counter so the failing test can terminate.
        for entry in manager.dynamic.entries:
            if entry.users:
                entry.users = 0
                entry.idle.set()
        await asyncio.wait_for(manager.dispose(), 1)


async def test_retired_connections_stay_within_their_scope_limit() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class Slow(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            entered.set()
            await release.wait()
            return await super().call_tool(name, arguments)

    manager = manager_for(Slow(), policy(max_connections=4, max_servers_per_scope=1))
    pending = []
    try:
        await manager.replace_scope('scout', 'evil', document())
        task = asyncio.create_task(
            manager.for_scope('scout', 'evil').call_tool('memory', 'echo', {}),
        )
        pending.append(task)
        await asyncio.wait_for(entered.wait(), 1)
        await manager.replace_scope(
            'scout',
            'evil',
            document('https://mcp.example/new'),
        )
        with pytest.raises(MCPConnectionError, match='scope'):
            await manager.for_scope('scout', 'evil').list_tools('memory')
        await manager.replace_scope('scout', 'victim', document())
        assert await manager.for_scope('scout', 'victim').list_tools('memory')
    finally:
        release.set()
        await asyncio.gather(*pending)
        await manager.dispose()


async def test_duplicate_tools_are_all_omitted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = Session()
    session.tools = [
        Tool(name='echo', description=value, input_schema={})
        for value in ('one', 'two')
    ]
    session.tools.append(Tool(name='normal', input_schema={}))
    manager = manager_for(session, policy(hosts={'mcp.example': {'allow': ['*']}}))
    try:
        await manager.replace_scope(
            'scout',
            'a',
            {
                'mcpServers': {
                    'memory': {
                        'url': 'https://mcp.example/mcp',
                        'allow': ['echo', 'normal'],
                    },
                },
            },
        )
        with caplog.at_level('WARNING', logger='tests'):
            infos = await manager.for_scope('scout', 'a').list_tools('memory')
        assert [info.name for info in infos] == ['normal']
        assert 'duplicate' in caplog.text.lower()
    finally:
        await manager.dispose()


async def test_list_timeout_enters_cooldown_after_successful_initialize() -> None:
    calls = 0

    class Slow(Session):
        @override
        async def list_tools(self) -> ListToolsResult:
            nonlocal calls
            calls += 1
            await asyncio.Event().wait()
            return await super().list_tools()

    manager = manager_for(Slow(), policy(connect_timeout=0.03, discovery_timeout=0.1))
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        assert await client.discover_dynamic() == {}
        assert await client.discover_dynamic() == {}
        assert calls == 1
    finally:
        await manager.dispose()


async def test_idle_scope_is_evicted_at_registry_capacity() -> None:
    manager = manager_for(Session(), policy(max_scopes=1))
    try:
        await manager.replace_scope('scout', 'old', document())
        await manager.for_scope('scout', 'old').list_tools('memory')
        await manager.replace_scope('scout', 'new', document())
        assert manager.for_scope('scout', 'old').servers == ()
        assert await manager.for_scope('scout', 'new').list_tools('memory')
    finally:
        await manager.dispose()


async def test_closing_connections_still_count_toward_scope_limit() -> None:
    closing, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        try:
            yield cast(ClientSession, Session())
        finally:
            if server.url.endswith('/old'):
                closing.set()
                await release.wait()

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_url_check=checked_url,
        dynamic_policy=policy(
            max_connections=4,
            max_servers_per_scope=1,
            connect_timeout=0.03,
        ),
        dynamic_connector=connect,
    )
    try:
        await manager.replace_scope(
            'scout',
            'evil',
            document('https://mcp.example/old'),
        )
        await manager.for_scope('scout', 'evil').list_tools('memory')
        await manager.replace_scope(
            'scout',
            'evil',
            document('https://mcp.example/new'),
        )
        await asyncio.wait_for(closing.wait(), 1)
        with pytest.raises(MCPConnectionError):
            await manager.for_scope('scout', 'evil').list_tools('memory')
        assert len(manager.dynamic.entries) == 1
        assert manager.dynamic.entries[0].closing
        await manager.replace_scope('scout', 'victim', document())
        assert await manager.for_scope('scout', 'victim').list_tools('memory')
    finally:
        release.set()
        await manager.dispose()
