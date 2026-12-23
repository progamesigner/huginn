import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from mcp import ClientSession
from mcp.shared.exceptions import MCPError as SDKError
from mcp.types import CallToolResult, ListToolsResult, TextContent

from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPServer, MCPToolError
from tests.helpers.logging import make_logger
from tests.unit.lib.mcp.test_dynamic import document, policy
from tests.unit.lib.mcp.test_dynamic_security import Session, manager_for


async def test_outside_cancellation_does_not_retire_healthy_connection() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class Waiting(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            entered.set()
            await release.wait()
            return await super().call_tool(name, arguments)

    manager = manager_for(Waiting())
    try:
        await manager.replace_scope('scout', 'a', document())
        task = asyncio.create_task(
            manager.for_scope('scout', 'a').call_tool('memory', 'echo', {}),
        )
        await asyncio.wait_for(entered.wait(), 1)
        entry = manager.dynamic.entries[0]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not entry.retired
        assert not manager.dynamic.cooldowns
        release.set()
        assert (
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
            == 'ok'
        )
    finally:
        release.set()
        await manager.dispose()


@pytest.mark.parametrize('kind', ['tool', 'rpc'])
async def test_ordinary_tool_error_does_not_cool_down_server(kind: str) -> None:
    class Once(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            self.calls += 1
            if self.calls == 1:
                if kind == 'rpc':
                    raise SDKError(-32602, 'REMOTE_SENTINEL' * 1000)
                return CallToolResult(
                    is_error=True,
                    content=[TextContent(type='text', text='REMOTE_SENTINEL')],
                    structured_content={'code': 'not_found'},
                )
            return CallToolResult(content=[TextContent(type='text', text='ok')])

    manager = manager_for(Once())
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        with pytest.raises(MCPToolError) as caught:
            await client.call_tool('memory', 'echo', {})
        assert caught.value.code == ('-32602' if kind == 'rpc' else 'not_found')
        assert 'REMOTE_SENTINEL' not in str(caught.value)
        assert not manager.dynamic.cooldowns
        assert await client.call_tool('memory', 'echo', {}) == 'ok'
    finally:
        await manager.dispose()


async def test_own_call_deadline_retires_connection() -> None:
    class Waiting(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            await asyncio.Event().wait()
            return await super().call_tool(name, arguments)

    manager = manager_for(Waiting(), policy(call_timeout=0.03))
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPConnectionError):
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
        assert manager.dynamic.cooldowns
    finally:
        await manager.dispose()


async def test_total_discovery_deadline_does_not_cool_down_queued_server() -> None:
    release = asyncio.Event()

    class Waiting(Session):
        @override
        async def list_tools(self) -> ListToolsResult:
            await release.wait()
            return await super().list_tools()

    manager = manager_for(
        Waiting(),
        policy(connect_timeout=0.3, discovery_timeout=0.03),
    )
    try:
        await manager.replace_scope('scout', 'a', document())
        assert await manager.for_scope('scout', 'a').discover_dynamic() == {}
        assert not manager.dynamic.cooldowns
        release.set()
        assert await manager.for_scope('scout', 'a').list_tools('memory')
    finally:
        release.set()
        await manager.dispose()


async def test_eviction_prefers_idle_open_connection_to_closing_one() -> None:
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
        dynamic_policy=policy(max_connections=3, connect_timeout=0.1),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope(
            'scout',
            'evil',
            document('https://mcp.example/evil'),
        )
        await manager.for_scope('scout', 'evil').list_tools('memory')
        await manager.replace_scope('scout', 'evil', {'mcpServers': {}})
        await asyncio.wait_for(closing.wait(), 1)
        for scope in ('one', 'two'):
            await manager.replace_scope('scout', scope, document())
            await manager.for_scope('scout', scope).list_tools('memory')
        await manager.replace_scope('scout', 'victim', document())
        async with asyncio.timeout(0.5):
            assert await manager.for_scope('scout', 'victim').list_tools('memory')
    finally:
        release.set()
        await manager.dispose()


@pytest.mark.parametrize('code', ['x' * 10000, 'bad\ncode', 'bad\u202ecode'])
async def test_dynamic_tool_error_codes_are_bounded(code: str) -> None:
    class Bad(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            return CallToolResult(
                is_error=True,
                content=[],
                structured_content={'code': code},
            )

    manager = manager_for(Bad())
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPToolError) as caught:
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
        assert caught.value.code is None
        assert len(str(caught.value)) < 100
        assert str(caught.value).isascii()
        assert not manager.dynamic.cooldowns
    finally:
        await manager.dispose()
