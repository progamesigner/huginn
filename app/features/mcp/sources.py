from collections.abc import Mapping
from typing import override

from app.features.agents.config import AgentConfig
from app.features.agents.contracts import ToolHarvest, ToolSource
from app.features.agents.entities import TurnScope, resolve_bindings
from lib.mcp import MCPClientContract, MCPError
from lib.observability import Logger

from .bridge import BriefGuard, build_mcp_tools


class MCPToolSource(ToolSource):
    discussion_source = True
    logger: Logger
    client: MCPClientContract

    def __init__(
        self,
        client: MCPClientContract,
        *,
        logger: Logger,
        guards: Mapping[str, BriefGuard] | None = None,
    ) -> None:
        self.guards = dict(guards or {})
        self.logger = logger.bind(component='mcp')
        self.client = client

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        collected = []
        unreachable = []
        for server, ref in agent.mcp.items():
            inject = resolve_bindings(ref.inject, ref.bind, scope)
            if inject is None:
                self.logger.info(
                    'mcp server %r omitted because bound keys are unavailable: %s',
                    server,
                    ', '.join(sorted(ref.bind)),
                )
                continue
            try:
                infos = await self.client.list_tools(server)
            except MCPError as error:
                self.logger.warning(
                    'agent references mcp server %r which is unavailable;'
                    ' skipping (%s)',
                    server,
                    error,
                )
                unreachable.append(server)
                continue

            tools = build_mcp_tools(
                self.client,
                server,
                infos,
                ref.allow,
                inject,
                ref.delegate,
                self.guards.get(server),
            )
            if not tools:
                self.logger.warning(
                    'mcp server %r contributed no tools for this agent (allow=%s)',
                    server,
                    list(ref.allow),
                )
            collected.extend(
                (tool.name, tool) for tool in tools if not tool.writes_brief
            )

        return ToolHarvest(tools=tuple(collected), unreachable=tuple(unreachable))
