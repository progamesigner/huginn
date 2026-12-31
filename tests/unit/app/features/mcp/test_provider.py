import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import Client, ClientSession
from mcp.server import mcpserver

from app.core.application import App
from app.features.mcp.config import MCPServerConfigList
from app.features.mcp.providers import MCPProvider, _build_servers
from app.providers.contributions import (
    AgentContributions,
    CoreContributions,
    MCPContributions,
)
from lib.mcp import MCPClientContract, MCPServer, MCPTransport, UnknownMCPServerError
from tests.helpers.settings import app_with, make_settings

_CONFIG = """version: 2
providers:
  openai:
    adapter: openai
    api_key: test
    models: [gpt-5-mini]

defaults:
  model: openai/gpt-5-mini

agents:
  scout:
    description: Research agent
    instructions: You are scout.

mcp_servers:
  memory:
    transport: http
    url: https://memory.test
    auth: secret-token
"""


def _echo_server() -> mcpserver.MCPServer:
    server = mcpserver.MCPServer('test')

    @server.tool()
    def echo(text: str) -> str:
        """Echo the text back to the caller."""
        return f'echoed: {text}'

    return server


@asynccontextmanager
async def _memory_connector(_: MCPServer) -> AsyncGenerator[ClientSession]:
    async with Client(_echo_server()) as client:
        yield client.session


def _with_memory(app: App) -> App:
    app.bind(MCPTransport, instance=MCPTransport(_memory_connector))
    return app


def test_build_servers_maps_auth_to_bearer_header() -> None:
    config = MCPServerConfigList.model_validate_json(
        json.dumps(
            {
                'memory': {
                    'transport': 'http',
                    'url': 'https://memory.test',
                    'auth': 'secret-token',
                },
                'stock': {'transport': 'http', 'url': 'https://stock.test'},
            },
        ),
    )

    servers = {server.name: server for server in _build_servers(config)}

    assert servers['memory'].headers == {'Authorization': 'Bearer secret-token'}
    assert servers['stock'].headers == {}
    assert servers['memory'].url == 'https://memory.test/'


async def test_provider_connects_configured_servers(tmp_path: Path) -> None:
    config = tmp_path / 'huginn.yaml'
    config.write_text(_CONFIG)

    container = _with_memory(app_with(make_settings(config_file=config))).build(
        AgentContributions(),
        CoreContributions(),
        MCPContributions(),
    )

    async with container:
        client = container.resolve(MCPClientContract)
        tools = await client.list_tools('memory')

    assert {tool.name for tool in tools} == {'echo'}


async def test_provider_serves_no_servers_without_a_config_file(tmp_path: Path) -> None:
    settings = make_settings(config_file=tmp_path / 'does-not-exist.yaml')
    container = _with_memory(app_with(settings)).build(
        MCPProvider(),
    )

    async with container:
        client = container.resolve(MCPClientContract)

        assert client.unavailable() == ()
        with pytest.raises(UnknownMCPServerError):
            await client.list_tools('memory')
