import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from mcp import ClientSession
from mcp.types import CallToolResult, ListToolsResult

from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPServer
from tests.helpers.logging import make_logger
from tests.unit.lib.mcp.test_dynamic import document, policy
from tests.unit.lib.mcp.test_dynamic_security import Session


class CheckedSession(Session):
    def __init__(self) -> None:
        super().__init__()
        self.open = False
        self.used_after_close = False

    @override
    async def list_tools(self) -> ListToolsResult:
        self.used_after_close |= not self.open
        if not self.open:
            raise RuntimeError('used after close')
        return await super().list_tools()

    @override
    async def call_tool(self, name: str, arguments: object) -> CallToolResult:
        self.used_after_close |= not self.open
        if not self.open:
            raise RuntimeError('used after close')
        return await super().call_tool(name, arguments)


async def test_cancelled_connect_waiters_do_not_reuse_closing_session() -> None:
    entered, connect, closing, close = (asyncio.Event() for _ in range(4))
    sessions = []

    @asynccontextmanager
    async def connector(_: MCPServer) -> AsyncGenerator[ClientSession]:
        session = CheckedSession()
        sessions.append(session)
        first = len(sessions) == 1
        try:
            if first:
                entered.set()
                await connect.wait()
            session.open = True
            yield cast(ClientSession, session)
        finally:
            session.open = False
            if first:
                closing.set()
                await close.wait()

    manager = MCPManager(
        [],
        connector,
        logger=make_logger(),
        dynamic_policy=policy(connect_timeout=0.3),
        dynamic_connector=connector,
        dynamic_url_check=checked_url,
    )
    calls = []
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        first = asyncio.create_task(client.call_tool('memory', 'echo', {}))
        await entered.wait()
        old = manager.dynamic.entries[0].connection
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        calls.append(asyncio.create_task(client.call_tool('memory', 'echo', {})))
        await asyncio.wait_for(old.stop.wait(), 1)
        connect.set()
        await asyncio.wait_for(closing.wait(), 1)
        calls.append(asyncio.create_task(client.call_tool('memory', 'echo', {})))
        async with asyncio.timeout(0.5):
            assert await calls[-1] == 'ok'
        close.set()
        assert await calls[0] == 'ok'
        assert not manager.dynamic.cooldowns
        assert all(not session.used_after_close for session in sessions)
    finally:
        connect.set()
        close.set()
        await asyncio.gather(*calls, return_exceptions=True)
        await manager.dispose()


async def test_initialize_deadline_survives_cancellation_inside_call_tool() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def connector(_: MCPServer) -> AsyncGenerator[ClientSession]:
        entered.set()
        await release.wait()
        yield cast(ClientSession, Session())

    manager = MCPManager(
        [],
        connector,
        logger=make_logger(),
        dynamic_policy=policy(connect_timeout=0.05, call_timeout=1),
        dynamic_connector=connector,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        first = asyncio.create_task(client.call_tool('memory', 'echo', {}))
        await entered.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        async with asyncio.timeout(0.4):
            with pytest.raises(MCPConnectionError):
                await client.call_tool('memory', 'echo', {})
    finally:
        release.set()
        await manager.dispose()


@pytest.mark.parametrize(
    'phase',
    ['connect', 'initialize', 'call', 'close', 'idle-end'],
)
@pytest.mark.parametrize('case', range(10))
async def test_seeded_cancellations_leave_next_healthy_call_usable(
    phase: str,
    case: int,
) -> None:
    import random

    rng = random.Random(91703 + case)
    entered, initializing, calling, closing = (asyncio.Event() for _ in range(4))
    connect, initialize, call, close = (asyncio.Event() for _ in range(4))
    sessions = []
    if phase != 'connect':
        connect.set()
    if phase != 'initialize':
        initialize.set()
    if phase != 'call':
        call.set()
    if phase != 'close':
        close.set()

    class Waiting(CheckedSession):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            calling.set()
            await call.wait()
            return await super().call_tool(name, arguments)

    @asynccontextmanager
    async def connector(_: MCPServer) -> AsyncGenerator[ClientSession]:
        session = Waiting()
        sessions.append(session)
        try:
            entered.set()
            await connect.wait()
            initializing.set()
            await initialize.wait()
            session.open = True
            yield cast(ClientSession, session)
        finally:
            session.open = False
            closing.set()
            await close.wait()

    manager = MCPManager(
        [],
        connector,
        logger=make_logger(),
        dynamic_policy=policy(
            connect_timeout=0.3,
            call_timeout=1,
            close_timeout=0.05,
        ),
        dynamic_connector=connector,
        dynamic_url_check=checked_url,
    )
    pending = []
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        task = asyncio.create_task(client.call_tool('memory', 'echo', {}))
        target = {'connect': entered, 'initialize': initializing, 'call': calling}
        if phase == 'idle-end':
            assert await task == 'ok'
            connection = manager.dynamic.entries[0].connection
            assert connection.task is not None
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            connection.task.cancel()
            await asyncio.gather(connection.task, return_exceptions=True)
        elif phase == 'close':
            assert await task == 'ok'
            await manager.replace_scope(
                'scout',
                'a',
                document('https://mcp.example/next'),
            )
            await asyncio.wait_for(closing.wait(), 1)
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            for closer in tuple(manager.dynamic.closers):
                closer.cancel()
        else:
            await asyncio.wait_for(target[phase].wait(), 1)
            if phase in {'connect', 'initialize'}:
                pending.extend(
                    asyncio.create_task(client.call_tool('memory', 'echo', {}))
                    for _ in range(2)
                )
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        connect.set()
        initialize.set()
        call.set()
        close.set()
        async with asyncio.timeout(1):
            assert await client.call_tool('memory', 'echo', {}) == 'ok'
            assert all(result == 'ok' for result in await asyncio.gather(*pending))
        assert not manager.dynamic.cooldowns
        assert all(not session.used_after_close for session in sessions)
    finally:
        connect.set()
        initialize.set()
        call.set()
        close.set()
        await asyncio.gather(*pending, return_exceptions=True)
        await manager.dispose()


async def test_stopped_dynamic_connection_is_never_connected() -> None:
    from tests.unit.lib.mcp.test_dynamic_security import manager_for

    manager = manager_for(Session())
    try:
        await manager.replace_scope('scout', 'a', document())
        await manager.for_scope('scout', 'a').list_tools('memory')
        connection = manager.dynamic.entries[0].connection
        assert connection.connected
        connection.request_stop()
        assert not connection.connected
    finally:
        await manager.dispose()
