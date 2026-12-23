from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast, override

import pytest
from httpx2 import LocalProtocolError
from mcp import ClientSession
from mcp.shared.exceptions import MCPError as SDKError
from mcp.types import CallToolResult, ListToolsResult
from pydantic import ValidationError

from lib.egress.urls import checked_url
from lib.mcp import MCPConnectionError, MCPManager, MCPServer, MCPToolError
from tests.helpers.logging import make_logger
from tests.unit.lib.mcp.test_dynamic import document, policy
from tests.unit.lib.mcp.test_dynamic_security import Session, manager_for


@pytest.mark.parametrize(
    'error',
    [
        SDKError(-32001, 'SENTINEL'),
        ValueError('redirect SENTINEL'),
        ValidationError.from_exception_data('remote', []),
    ],
)
async def test_one_bad_discovery_preserves_healthy_server(error: Exception) -> None:
    class Bad(Session):
        @override
        async def list_tools(self) -> ListToolsResult:
            raise error

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        yield cast(ClientSession, Bad() if server.name == 'bad' else Session())

    manager = MCPManager(
        [],
        connect,
        logger=make_logger(),
        dynamic_policy=policy(),
        dynamic_connector=connect,
        dynamic_url_check=checked_url,
    )
    try:
        await manager.replace_scope(
            'scout',
            'a',
            {
                'mcpServers': {
                    name: {'url': 'https://mcp.example/mcp', 'allow': ['echo']}
                    for name in ('bad', 'good')
                },
            },
        )
        result = await manager.for_scope('scout', 'a').discover_dynamic()
        assert set(result) == {'good'}
    finally:
        await manager.dispose()


async def test_remote_call_error_is_fixed_and_does_not_echo_remote_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Bad(Session):
        @override
        async def call_tool(self, name: str, arguments: object) -> CallToolResult:
            raise SDKError(-32001, 'SENTINEL' * 150000)

    manager = manager_for(Bad())
    try:
        await manager.replace_scope('scout', 'a', document())
        with pytest.raises(MCPToolError) as caught:
            await manager.for_scope('scout', 'a').call_tool('memory', 'echo', {})
        assert 'SENTINEL' not in str(caught.value)
        assert len(str(caught.value)) < 500
        assert 'SENTINEL' not in caplog.text
    finally:
        await manager.dispose()


@pytest.mark.parametrize(
    'error',
    [
        SDKError(-32001, 'SENTINEL' * 150000),
        LocalProtocolError("Illegal header value b'Bearer SENTINEL '"),
    ],
)
async def test_initialize_errors_and_logs_never_expose_remote_text(
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        raise error
        yield cast(ClientSession, Session())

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
        with (
            caplog.at_level('DEBUG', logger='tests'),
            pytest.raises(MCPConnectionError) as caught,
        ):
            await manager.for_scope('scout', 'a').list_tools('memory')
        assert 'SENTINEL' not in str(caught.value)
        assert 'SENTINEL' not in caplog.text
        assert len(str(caught.value)) < 500
        assert all(len(record.getMessage()) < 500 for record in caplog.records)
    finally:
        await manager.dispose()
