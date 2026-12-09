import json
import time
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

# NOTE: a job calls tools in bursts; listing every server on each call is wasted work
TOOLS_TTL = 60.0


class WorkerTools(WorkerToolsContract):
    """Lends a job the MCP tools its agent has in chat, with the same scope injected."""

    source: MCPToolSource
    config: Callable[[], HuginnConfig]
    clock: Callable[[], float]
    cache: dict[JobOrigin, tuple[float, dict[str, MCPTool]]]

    def __init__(
        self,
        source: MCPToolSource,
        config: Callable[[], HuginnConfig],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self.config = config
        self.clock = clock
        self.cache = {}

    async def _tools(self, origin: JobOrigin) -> dict[str, MCPTool]:
        now = self.clock()
        self.cache = {
            key: entry
            for key, entry in self.cache.items()
            if now - entry[0] < TOOLS_TTL
        }
        if (cached := self.cache.get(origin)) is not None:
            return cached[1]
        tools = await self._collect(origin)
        self.cache[origin] = (now, tools)
        return tools

    async def _collect(self, origin: JobOrigin) -> dict[str, MCPTool]:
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
            display_name=origin.display_name,
            memory_scope=origin.memory_scope,
            bindings=origin.bindings,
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
