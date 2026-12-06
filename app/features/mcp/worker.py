import json
from collections.abc import Callable, Mapping
from typing import override

from pydantic import JsonValue

from app.contracts.jobs import JobOrigin, WorkerTool, WorkerToolsContract
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.entities import TurnScope

from .bridge import MCPTool
from .exceptions import UnknownWorkerToolError
from .sources import MCPToolSource


class WorkerTools(WorkerToolsContract):
    """Lends a job the MCP tools its agent has in chat, with the same scope injected."""

    source: MCPToolSource
    config: Callable[[], HuginnConfig]

    def __init__(
        self,
        source: MCPToolSource,
        config: Callable[[], HuginnConfig],
    ) -> None:
        self.source = source
        self.config = config

    async def _tools(self, origin: JobOrigin) -> dict[str, MCPTool]:
        agent = self.config().section(AGENTS).root.get(origin.agent)
        if agent is None:
            return {}
        scope = TurnScope(
            actor=origin.actor,
            agent=origin.agent,
            channel=origin.channel,
            chat=origin.chat,
            account=origin.account,
            handle=origin.handle,
            memory_scope=origin.memory_scope,
        )
        harvest = await self.source.collect(agent, scope)
        tools = dict[str, MCPTool]()
        # NOTE: the harness names its own server, so tools keep the server's bare
        # names; the first server to offer a name wins
        for _, tool in harvest.tools:
            if isinstance(tool, MCPTool):
                tools.setdefault(tool.tool, tool)
        return tools

    @override
    async def list(self, origin: JobOrigin) -> tuple[WorkerTool, ...]:
        listed = list[WorkerTool]()
        for name, tool in (await self._tools(origin)).items():
            schema = tool.schema()
            listed.append(
                WorkerTool(
                    name=name,
                    description=tool.description,
                    input_schema=schema if isinstance(schema, dict) else {},
                ),
            )
        return tuple(listed)

    @override
    async def call(
        self,
        origin: JobOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        tool = (await self._tools(origin)).get(name)
        if tool is None:
            raise UnknownWorkerToolError(f'unknown tool {name!r}')
        output = await tool.invoke(json.dumps(dict(arguments)))
        return output if isinstance(output, str) else output.text
