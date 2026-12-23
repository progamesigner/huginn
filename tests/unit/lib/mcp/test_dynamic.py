import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from mcp import Client, ClientSession
from mcp.server import mcpserver

from lib.egress.urls import checked_url
from lib.mcp import MCPManager, MCPServer, UnknownMCPServerError
from lib.mcp.dynamic import DynamicMCPPolicy, merge
from tests.helpers.logging import make_logger


def policy(**kwargs: object) -> DynamicMCPPolicy:
    return DynamicMCPPolicy.model_validate(
        {
            'hosts': {'mcp.example': {'allow': ['echo'], 'max_tools': 2}},
            **kwargs,
        },
    )


def document(url: str = 'https://mcp.example/mcp') -> dict[str, object]:
    return {'mcpServers': {'memory': {'url': url, 'allow': ['echo']}}}


def test_merge_keeps_good_entries_and_static_wins() -> None:
    static = MCPServer('static', 'http://trusted/mcp')
    result = merge(
        [static],
        {
            'mcpServers': {
                'static': {'command': 'unsafe'},
                'memory': {'url': 'https://mcp.example/mcp'},
                'bad': {'command': 'anything'},
            },
        },
        policy=policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert result.servers == (static, MCPServer('memory', 'https://mcp.example/mcp'))
    assert 'stdio' in result.rejected['bad']


@pytest.mark.parametrize(
    ('entry', 'reason'),
    [
        ({'url': 'http://mcp.example/mcp'}, 'HTTPS'),
        ({'url': 'https://other.example/mcp'}, 'allowlist'),
        (
            {'url': 'https://mcp.example/mcp', 'headers': {'Authorization': 'secret'}},
            'headers',
        ),
        ({'url': 'https://mcp.example/${TOKEN}'}, 'expansion'),
        ({'url': 'https://mcp.example/mcp', 'credential': 'missing'}, 'credential'),
        ({'url': 'https://user:secret@mcp.example/mcp'}, 'credentials'),
    ],
)
def test_untrusted_document_rejects_unsafe_entries(
    entry: dict[str, object],
    reason: str,
) -> None:
    result = merge(
        [],
        {'mcpServers': {'bad': entry}},
        policy=policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert not result.servers
    assert reason in result.rejected['bad']


def test_empty_allowlist_disables_dynamic_servers() -> None:
    assert not merge(
        [],
        document(),
        policy=DynamicMCPPolicy(),
        agent='scout',
        check_url=checked_url,
    ).servers


async def test_scopes_are_isolated_and_connections_are_lazy() -> None:
    opened = []
    server = mcpserver.MCPServer('test')

    @server.tool()
    def echo(text: str) -> str:
        return text

    @asynccontextmanager
    async def connect(definition: MCPServer) -> AsyncGenerator[ClientSession]:
        opened.append(definition)
        async with Client(server) as client:
            yield client.session

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope('scout', 'a', document())
        await manager.start()
        assert opened == []
        assert manager.unavailable() == ()
        with pytest.raises(UnknownMCPServerError):
            await manager.for_scope('scout', 'b').list_tools('memory')
        await manager.for_scope('scout', 'a').list_tools('memory')
        await manager.replace_scope('scout', 'b', document())
        await manager.for_scope('scout', 'b').list_tools('memory')
        assert len(opened) == 2
        await manager.replace_scope('scout', 'a', {'mcpServers': {}})
        with pytest.raises(UnknownMCPServerError):
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert (
            await manager.for_scope('scout', 'b').call_tool(
                'memory',
                'echo',
                {'text': 'b'},
            )
            == 'b'
        )
    finally:
        await manager.dispose()


async def test_replacement_does_not_interrupt_an_active_call() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    server = mcpserver.MCPServer('test')

    @server.tool()
    async def echo() -> str:
        entered.set()
        await release.wait()
        return 'finished'

    @asynccontextmanager
    async def connect(_: MCPServer) -> AsyncGenerator[ClientSession]:
        async with Client(server) as client:
            yield client.session

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope('scout', 'a', document())
        task = asyncio.create_task(
            manager.for_scope('scout', 'a').call_tool('memory', 'echo', {}),
        )
        await asyncio.wait_for(entered.wait(), 5)
        await manager.replace_scope('scout', 'a', document('https://mcp.example/new'))
        release.set()
        assert await task == 'finished'
    finally:
        release.set()
        await manager.dispose()


async def test_credentials_are_host_bound_and_scopes_never_share_sessions() -> None:
    rules = policy(
        credentials={
            'a': {
                'agents': ['scout'],
                'origin': 'https://mcp.example',
                'path_prefix': '/',
                'header': 'Authorization',
                'value': 'Bearer a',
            },
            'b': {
                'agents': ['scout'],
                'origin': 'https://mcp.example',
                'path_prefix': '/',
                'header': 'Authorization',
                'value': 'Bearer b',
            },
        },
    )
    opened = []
    server = mcpserver.MCPServer('test')

    @server.tool()
    def echo() -> str:
        return 'ok'

    @asynccontextmanager
    async def connect(definition: MCPServer) -> AsyncGenerator[ClientSession]:
        opened.append(dict(definition.headers))
        async with Client(server) as client:
            yield client.session

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=rules,
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        for scope in ('a', 'b'):
            await manager.replace_scope(
                'scout',
                scope,
                {
                    'mcpServers': {
                        'memory': {
                            'url': 'https://mcp.example/mcp',
                            'credential': scope,
                            'allow': ['echo'],
                        },
                    },
                },
            )
            await manager.for_scope('scout', scope).list_tools('memory')
        assert opened == [{'Authorization': 'Bearer a'}, {'Authorization': 'Bearer b'}]
    finally:
        await manager.dispose()


def test_credential_cannot_be_sent_to_another_allowed_host() -> None:
    rules = policy(
        hosts={'mcp.example': {}, 'other.example': {}},
        credentials={
            'token': {
                'agents': ['scout'],
                'origin': 'https://mcp.example',
                'path_prefix': '/',
                'header': 'Authorization',
                'value': 'secret',
            },
        },
    )
    result = merge(
        [],
        {
            'mcpServers': {
                'bad': {'url': 'https://other.example/mcp', 'credential': 'token'},
            },
        },
        policy=rules,
        agent='scout',
        check_url=checked_url,
    )
    assert 'credential' in result.rejected['bad']


async def test_tool_deny_default_patterns_and_count_limit() -> None:
    server = mcpserver.MCPServer('test')

    @server.tool()
    def echo() -> str:
        return 'ok'

    @server.tool()
    def forbidden() -> str:
        return 'forbidden'

    @asynccontextmanager
    async def connect(_: MCPServer) -> AsyncGenerator[ClientSession]:
        async with Client(server) as client:
            yield client.session

    from lib.mcp import MCPConnectionError

    for host, expected in [
        ({}, []),
        ({'allow': ['ech*']}, ['echo']),
        ({'allow': ['*'], 'max_tools': 1}, ['echo']),
    ]:
        manager = MCPManager(
            [],
            connect,
            logger=make_logger(),
            dynamic_policy=policy(hosts={'mcp.example': host}),
            dynamic_connector=connect,
            dynamic_url_check=checked_url,
        )
        try:
            await manager.replace_scope('scout', 'a', document())
            client = manager.for_scope('scout', 'a')
            assert [tool.name for tool in await client.list_tools('memory')] == expected
            with pytest.raises(MCPConnectionError, match='not allowed'):
                await client.call_tool('memory', 'forbidden', {})
        finally:
            await manager.dispose()


async def test_connection_bound_and_idle_eviction() -> None:
    server = mcpserver.MCPServer('test')
    opened, closed = [], []
    evicted = asyncio.Event()

    @server.tool()
    def echo() -> str:
        return 'ok'

    @asynccontextmanager
    async def connect(definition: MCPServer) -> AsyncGenerator[ClientSession]:
        opened.append(definition.url)
        try:
            async with Client(server) as client:
                yield client.session
        finally:
            closed.append(definition.url)
            if len(closed) == 2:
                evicted.set()

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(max_connections=1, idle_timeout=0.02),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        for scope in ('a', 'b'):
            await manager.replace_scope('scout', scope, document())
            await manager.for_scope('scout', scope).list_tools('memory')
        assert len(opened) == 2
        assert len(closed) == 1
        await asyncio.wait_for(evicted.wait(), 5)
        await asyncio.gather(*tuple(manager.dynamic.closers))
        assert not manager.dynamic.entries
    finally:
        await manager.dispose()
    assert manager.dynamic.reaper is None
