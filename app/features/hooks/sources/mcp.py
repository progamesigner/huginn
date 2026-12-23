import json
from collections.abc import Mapping

from pydantic import JsonValue

from app.features.hooks.config import MCPHookConfig
from lib.mcp import MCPClientContract


def _text(raw: str) -> str:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        if data.get('isError'):
            raise ValueError('hook tool failed')
        for key in ('rendered', 'content'):
            if isinstance(value := data.get(key), str):
                return value
    raise ValueError('hook response must contain text')


def content(value: str, *, raw: bool) -> str:
    """A turn hook's text, or an event hook's answer as it came unless it failed."""
    if not raw:
        return _text(value)
    try:
        data = json.loads(value)
    except ValueError:
        return value
    if isinstance(data, dict) and data.get('isError'):
        raise ValueError('hook tool failed')
    return value


async def call(
    client: MCPClientContract,
    config: MCPHookConfig,
    added: Mapping[str, JsonValue],
) -> str:
    return content(
        await client.call_tool(
            config.server,
            config.tool,
            {**config.arguments, **added},
        ),
        raw=True,
    )


async def read(
    client: MCPClientContract,
    config: MCPHookConfig,
    bound: Mapping[str, JsonValue],
) -> str:
    return _text(
        await client.call_tool(
            config.server,
            config.tool,
            {**config.arguments, **bound},
        ),
    )
