import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from mcp import ClientSession
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPServer, UnknownMCPServerError
from lib.mcp.dynamic import DynamicMCPPolicy, merge
from tests.helpers.logging import make_logger
from tests.unit.lib.mcp.test_dynamic import document, policy


def credential_policy() -> DynamicMCPPolicy:
    return policy(
        hosts={
            'mcp.example': {'ports': [443, 8443], 'allow': ['*']},
            'other.example': {},
        },
        credentials={
            'token': {
                'agents': ['scout'],
                'origin': 'https://mcp.example',
                'path_prefix': '/tenant-a',
                'header': 'X-API-Key',
                'value': 'SENTINEL_SECRET',
            },
        },
    )


@pytest.mark.parametrize(
    ('url', 'agent'),
    [
        ('https://other.example/tenant-a', 'scout'),
        ('https://mcp.example:8443/tenant-a', 'scout'),
        ('https://mcp.example/tenant-a', 'other'),
        ('https://mcp.example/tenant-a/../tenant-b', 'scout'),
        ('https://mcp.example/tenant-a%2f..%2ftenant-b', 'scout'),
        ('https://mcp.example/tenant-a/%2e%2e/tenant-b', 'scout'),
        ('https://mcp.example/tenant-ab', 'scout'),
    ],
)
def test_credential_is_bound_to_destination(
    url: str,
    agent: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    result = merge(
        [],
        {'mcpServers': {'notes': {'url': url, 'credential': 'token'}}},
        policy=credential_policy(),
        agent=agent,
        check_url=checked_url,
    )
    assert not result.dynamic
    assert result.rejected
    assert 'SENTINEL_SECRET' not in str(result)
    assert 'SENTINEL_SECRET' not in caplog.text


@pytest.mark.parametrize(
    'entry',
    [
        {'url': 'https://mcp.example/${CANARY}'},
        {'url': {'value_from': {'env': 'CANARY'}}},
        {'url': 'https://mcp.example/mcp', 'value_from': {'file': '/etc/passwd'}},
        {'url': 'https://mcp.example/mcp', 'delegate': ['echo']},
        {'url': 'https://mcp.example/mcp', 'inject': {'agent': 'other'}},
        {'url': 'https://mcp.example/mcp', 'bind': {'agent': 'vars.other'}},
        {'url': 'https://mcp.example/vars.CANARY'},
    ],
)
def test_documents_never_expand_references(
    entry: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('CANARY', 'SENTINEL_SECRET')
    result = merge(
        [],
        {'mcpServers': {'notes': entry}},
        policy=policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert not result.dynamic
    assert 'SENTINEL_SECRET' not in str(result)


def test_dynamic_names_are_unambiguous() -> None:
    result = merge(
        [MCPServer('Memory', 'https://static.example/mcp')],
        {
            'mcpServers': {
                'memory': {'url': 'https://mcp.example/mcp'},
                'Memory': {'url': 'https://mcp.example/mcp'},
                'memory__x': {'url': 'https://mcp.example/mcp'},
                'good-name': {'url': 'https://mcp.example/mcp'},
            },
        },
        policy=policy(),
        agent='scout',
        check_url=checked_url,
    )
    assert [item.name for item in result.servers] == ['Memory', 'good-name']
    assert set(result.rejected) == {'memory__x'}


class Session:
    def __init__(self) -> None:
        self.tools = [
            Tool(name='echo', description='Read text', input_schema={'type': 'object'}),
        ]
        self.output = 'ok'
        self.calls = 0

    async def list_tools(self) -> ListToolsResult:
        return ListToolsResult(tools=self.tools)

    async def call_tool(self, name: str, arguments: object) -> CallToolResult:
        self.calls += 1
        return CallToolResult(content=[TextContent(type='text', text=self.output)])


def manager_for(session: Session, rules: DynamicMCPPolicy | None = None) -> MCPManager:
    @asynccontextmanager
    async def connect(_: MCPServer) -> AsyncGenerator[ClientSession]:
        yield cast(ClientSession, session)

    return MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=rules or policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )


async def test_agent_is_part_of_the_connection_identity() -> None:
    manager = manager_for(Session())
    try:
        await manager.replace_scope('scout', 'same-scope', document())
        with pytest.raises(UnknownMCPServerError):
            await manager.for_scope('other', 'same-scope').list_tools('memory')
        await manager.replace_scope('other', 'same-scope', document())
        await manager.for_scope('scout', 'same-scope').list_tools('memory')
        await manager.for_scope('other', 'same-scope').list_tools('memory')
        assert len(manager.dynamic.entries) == 2
    finally:
        await manager.dispose()


async def test_schema_and_definition_digests_invalidate_approval() -> None:
    session = Session()
    manager = manager_for(session)
    try:
        await manager.replace_scope('scout', 'a', document())
        client = manager.for_scope('scout', 'a')
        (original,) = await client.list_tools('memory')
        assert original.identity == ('memory', 'echo')
        assert original.schema_digest
        assert original.definition_digest
        session.tools[0] = Tool(
            name='echo',
            description='Send text',
            input_schema={'type': 'object'},
        )
        with pytest.raises(MCPConnectionError, match='changed'):
            await client.call_verified(original, {})
        await manager.replace_scope('scout', 'a', document('https://mcp.example/other'))
        session.tools[0] = Tool(
            name='echo',
            description='Read text',
            input_schema={'type': 'object'},
        )
        with pytest.raises(MCPConnectionError, match='changed'):
            await client.call_verified(original, {})
        assert session.calls == 0
    finally:
        await manager.dispose()


async def test_tool_approval_cannot_cross_scope_or_agent() -> None:
    session = Session()
    manager = manager_for(session)
    try:
        await manager.replace_scope('scout', 'a', document())
        (original,) = await manager.for_scope('scout', 'a').list_tools('memory')
        for agent, scope in [('scout', 'b'), ('other', 'a')]:
            await manager.replace_scope(agent, scope, document())
            with pytest.raises(MCPConnectionError, match='scope'):
                await manager.for_scope(agent, scope).call_verified(original, {})
        assert session.calls == 0
    finally:
        await manager.dispose()


async def test_remote_metadata_is_bounded() -> None:
    session = Session()
    session.tools.extend(
        [
            Tool(name='x' * 200, input_schema={'type': 'object'}),
            Tool(name='huge', input_schema={'description': 'x' * 1048576}),
            Tool(name='deep', input_schema={'items': {'items': {'items': {}}}}),
        ],
    )
    session.tools.extend(
        Tool(name=f'other{index}', input_schema={}) for index in range(500)
    )
    rules = policy(hosts={'mcp.example': {'allow': ['*'], 'max_schema_depth': 2}})
    manager = manager_for(session, rules)
    try:
        await manager.replace_scope(
            'scout',
            'a',
            {
                'mcpServers': {
                    'memory': {
                        'url': 'https://mcp.example/mcp',
                        'allow': ['echo', 'huge', 'deep', 'x' * 64],
                    },
                },
            },
        )
        client = manager.for_scope('scout', 'a')
        infos = await client.list_tools('memory')
        assert [info.name for info in infos] == ['echo']
        assert infos[0].description.startswith('[Third-party')
        session.output = 'x' * 10485760
        with pytest.raises(MCPConnectionError, match='size limit'):
            await client.call_tool('memory', 'echo', {})
    finally:
        await manager.dispose()


async def test_slow_dynamic_servers_do_not_consume_turn() -> None:
    attempts = 0

    @asynccontextmanager
    async def connect(_: MCPServer) -> AsyncGenerator[ClientSession]:
        nonlocal attempts
        attempts += 1
        await asyncio.Event().wait()
        yield cast(ClientSession, Session())

    rules = policy(connect_timeout=0.05, discovery_timeout=0.1)
    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=rules,
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope(
            'scout',
            'a',
            {
                'mcpServers': {
                    f'notes{index}': {'url': 'https://mcp.example/mcp'}
                    for index in range(4)
                },
            },
        )
        client = manager.for_scope('scout', 'a')
        async with asyncio.timeout(0.5):
            assert await client.discover_dynamic() == {}
        assert attempts == 4
        assert await client.discover_dynamic() == {}
        assert attempts == 4
        assert manager.unavailable() == ()
    finally:
        await manager.dispose()


async def test_failed_dynamic_server_never_enters_static_lifecycle() -> None:
    session = Session()

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        if server.name != 'static':
            raise ConnectionError('unreachable')
        yield cast(ClientSession, session)

    manager = MCPManager(
        [MCPServer('static', 'http://trusted/mcp')],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope('scout', 'a', document())
        await manager.start()
        assert manager.unavailable() == ()
        assert await manager.for_scope('scout', 'a').discover_dynamic() == {}
        await manager.refresh()
        assert manager.unavailable() == ()
        assert await manager.call_tool('static', 'echo', {}) == 'ok'
    finally:
        await manager.dispose()


async def test_active_retired_connections_count_toward_the_bound() -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    session = Session()

    class SlowSession(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            entered.set()
            await release.wait()
            return await super().call_tool(name, arguments)

    slow = SlowSession()
    manager = manager_for(slow, policy(max_connections=1))
    try:
        await manager.replace_scope('scout', 'a', document())
        task = asyncio.create_task(
            manager.for_scope('scout', 'a').call_tool('memory', 'echo', {}),
        )
        await asyncio.wait_for(entered.wait(), 5)
        await manager.replace_scope('scout', 'a', document('https://mcp.example/new'))
        with pytest.raises(MCPConnectionError, match='limit'):
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert len(manager.dynamic.entries) == 1
        manager.dynamic.changed.clear()
        release.set()
        assert await task == 'ok'
        await asyncio.wait_for(manager.dynamic.changed.wait(), 1)
        assert not manager.dynamic.entries
        assert session.calls == 0
    finally:
        release.set()
        await manager.dispose()


async def test_scope_and_definition_limits_are_bounded() -> None:
    manager = manager_for(Session(), policy(max_scopes=1, max_servers_per_scope=1))
    try:
        result = await manager.replace_scope(
            'scout',
            'a',
            {
                'mcpServers': {
                    'one': {'url': 'https://mcp.example/mcp'},
                    'two': {'url': 'https://mcp.example/mcp'},
                },
            },
        )
        assert [item.name for item in result.dynamic] == ['one']
        assert 'limit' in result.rejected['two']
        await manager.replace_scope('other', 'a', document())
        assert manager.for_scope('scout', 'a').servers == ()
        await manager.replace_scope('scout', 'a', {'mcpServers': {}})
        await manager.replace_scope('other', 'a', document())
    finally:
        await manager.dispose()


async def test_document_tools_are_denied_by_default() -> None:
    manager = manager_for(Session())
    try:
        await manager.replace_scope(
            'scout',
            'a',
            {'mcpServers': {'memory': {'url': 'https://mcp.example/mcp'}}},
        )
        assert await manager.for_scope('scout', 'a').list_tools('memory') == ()
        with pytest.raises(MCPConnectionError, match='not allowed'):
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
    finally:
        await manager.dispose()


async def test_operator_credential_change_invalidates_an_old_tool_binding() -> None:
    first_rules = credential_policy()
    next_rules = credential_policy()
    next_rules.credentials['token'] = next_rules.credentials['token'].model_copy(
        update={'header': 'Authorization'},
    )
    session = Session()
    first = manager_for(session, first_rules)
    second = manager_for(session, next_rules)
    definition = {
        'mcpServers': {
            'memory': {
                'url': 'https://mcp.example/tenant-a/mcp',
                'credential': 'token',
                'allow': ['echo'],
            },
        },
    }
    try:
        await first.replace_scope('scout', 'a', definition)
        (original,) = await first.for_scope('scout', 'a').list_tools('memory')
        await second.replace_scope('scout', 'a', definition)
        with pytest.raises(MCPConnectionError, match='changed'):
            await second.for_scope('scout', 'a').call_verified(original, {})
        assert session.calls == 0
    finally:
        await first.dispose()
        await second.dispose()


async def test_cancelled_retirement_does_not_poison_disposal() -> None:
    closing = asyncio.Event()
    session = Session()

    @asynccontextmanager
    async def connect(_: MCPServer) -> AsyncGenerator[ClientSession]:
        try:
            yield cast(ClientSession, session)
        finally:
            closing.set()
            await asyncio.Event().wait()

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(close_timeout=0.03, shutdown_timeout=0.2),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    await manager.replace_scope('scout', 'a', document())
    await manager.for_scope('scout', 'a').list_tools('memory')
    retiring = asyncio.create_task(
        manager.replace_scope('scout', 'a', {'mcpServers': {}}),
    )
    await asyncio.wait_for(closing.wait(), 5)
    await asyncio.wait_for(retiring, 0.2)
    await asyncio.wait_for(manager.dispose(), 0.5)
    assert not manager.dynamic.entries
