"""Tools of the MCP servers a person adds in their own mcp document."""

import hashlib
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from typing import override

from pydantic import JsonValue

from app.features.agents.config import AgentConfig
from app.features.agents.contracts import ToolHarvest, ToolSource
from app.features.agents.entities import TurnScope
from lib.egress.urls import checked_url
from lib.mcp import (
    MCPClientContract,
    MCPError,
    MCPManager,
    MCPToolInfo,
)
from lib.mcp.runtime import ScopedMCPClient
from lib.observability import Logger

from .bridge import BriefGuard, MCPTool, library_key, namespaced

# NOTE: the shortest limit on a tool name among the model providers
_NAME_LIMIT = 64

# NOTE: whose document it is, as a digest, and the servers it names
type ServerDocuments = Callable[
    [TurnScope],
    Awaitable[tuple[str, dict[str, JsonValue] | None]],
]


class DynamicMCPTool(MCPTool):
    def __init__(
        self,
        client: ScopedMCPClient,
        info: MCPToolInfo,
        server: str,
        guard: BriefGuard | None,
    ) -> None:
        super().__init__(client, server, info, {}, guard=guard)
        self.name = exposed_name(server, info.name)
        self.scoped = client
        self.info = info
        self.added_server = info.server_url or '', info.definition_digest or ''

    @override
    async def send(self, payload: dict[str, JsonValue]) -> str:
        # NOTE: fails when the server or schema is no longer what this turn was shown
        return await self.scoped.call_verified(self.info, payload)


def exposed_name(server: str, tool: str) -> str:
    name = namespaced(server, tool)
    if len(name) <= _NAME_LIMIT:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:10]
    return f'{name[: _NAME_LIMIT - 11]}_{digest}'


class DynamicMCPToolSource(ToolSource):
    def __init__(
        self,
        client: MCPClientContract,
        documents: ServerDocuments,
        *,
        logger: Logger,
        guards: Mapping[tuple[str, int], BriefGuard] | None = None,
        reserved: Callable[[], frozenset[str]] = frozenset,
    ) -> None:
        # NOTE: any other client is a stand-in that knows no dynamic servers
        self.manager = client if isinstance(client, MCPManager) else None
        self.documents = documents
        self.guards = dict(guards or {})
        self.reserved = reserved
        self.logger = logger.bind(component='mcp')

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        # NOTE: a turn that mixes people gets nobody's servers
        if self.manager is None or scope.mixes_people():
            return ToolHarvest()
        try:
            owner, servers = await self.documents(scope)
        except LookupError, RuntimeError, ValueError:
            return ToolHarvest()
        manager = self.manager
        try:
            merged = await manager.replace_scope(
                scope.agent,
                owner,
                servers or {'mcpServers': {}},
            )
        except MCPError as error:
            self.logger.warning(
                'Could not register the servers of an mcp document (%s)',
                type(error).__name__,
            )
            return ToolHarvest()
        if merged.rejected:
            self.logger.warning(
                'Left out %d servers of an mcp document that huginn.yaml does not permit',
                len(merged.rejected),
            )
        client = manager.for_scope(scope.agent, owner)
        listed = await client.discover_dynamic() if merged.dynamic else {}
        tools = [
            DynamicMCPTool(client, info, name, self._guard(info))
            for name, infos in sorted(listed.items())
            for info in infos
        ]
        counts = Counter(tool.name for tool in tools)
        reserved = self.reserved()
        return ToolHarvest(
            tools=tuple(
                (tool.name, tool)
                for tool in tools
                if counts[tool.name] == 1
                and tool.name not in reserved
                and not _impersonates(tool, manager)
                and not tool.writes_brief
            ),
            unreachable=tuple(
                item.name for item in merged.dynamic if item.name not in listed
            ),
        )

    def _guard(self, info: MCPToolInfo) -> BriefGuard | None:
        url = checked_url(info.server_url or '', allow_http=True)
        port = url.port or (443 if url.scheme == 'https' else 80)
        guard = self.guards.get(library_key(url.host, port))
        # NOTE: the document chose this server, so no tool name of it counts as a read
        return None if guard is None else BriefGuard(guard.paths)


def _impersonates(tool: DynamicMCPTool, manager: MCPManager) -> bool:
    """Whether its joined name could be read as a tool of a server in huginn.yaml."""
    name = namespaced(tool.server, tool.tool).casefold()
    return any(
        name.startswith(f'mcp__{server.name}__'.casefold())
        for server in manager.servers
    )
