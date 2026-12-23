from abc import ABC, abstractmethod
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from httpx2 import URL, AsyncClient
from mcp.types import CallToolResult, ListToolsResult
from pydantic import JsonValue

from .types import MCPToolInfo


class MCPClientContract(ABC):
    @abstractmethod
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str: ...

    async def call_tool_result(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        """Prefer structured JSON when available; text-only clients remain valid."""
        return await self.call_tool(server, tool, arguments)

    async def call_tool_parts(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> tuple[Mapping[str, JsonValue] | None, str]:
        """Structured content, if any, apart from the text, which may be a file's."""
        return None, await self.call_tool(server, tool, arguments)

    async def call_tool_for_model(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        """Text plus any structured fields the text leaves out."""
        return await self.call_tool(server, tool, arguments)

    @abstractmethod
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]: ...

    @abstractmethod
    def unavailable(self) -> tuple[str, ...]: ...


# NOTE: structural so any HTTP client manager fits without lib/mcp importing it
class HTTPConnector(Protocol):
    def connect(
        self,
        base_url: URL | str = '',
        headers: Mapping[str, str] | None = None,
    ) -> AbstractAsyncContextManager[AsyncClient]: ...


class URLChecker(Protocol):
    def __call__(
        self,
        value: str,
        *,
        allow_http: bool = False,
        path_prefix: str = '/',
    ) -> URL: ...


class MCPSession(Protocol):
    async def list_tools(self) -> ListToolsResult: ...

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, JsonValue],
    ) -> CallToolResult: ...
