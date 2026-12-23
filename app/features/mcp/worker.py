import json
import time
from collections.abc import Callable, Mapping, Sequence
from typing import override

from pydantic import JsonValue

from app.contracts.runs import RunOrigin, WorkerTool, WorkerToolsContract
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import Tool, ToolSource
from app.features.agents.entities import TurnScope
from app.features.identities.contracts import IdentityResolutionServiceContract

from .bridge import MCPTool
from .exceptions import UnknownWorkerToolError

# NOTE: a run calls tools in bursts; listing every server on each call is wasted work
TOOLS_TTL = 60.0
# NOTE: built-in tools that act on the chat or its runs and need no live turn to work
LENT = frozenset(
    {
        'reply_segment',
        'present_options',
        'ask_user',
        'propose_action',
        'react',
        'schedules',
        'runs',
        'create_callback',
    },
)


class WorkerTools(WorkerToolsContract):
    """The agent's own tools for a run it queued, built exactly as for its turns."""

    sources: Callable[[], Sequence[ToolSource]]
    config: Callable[[], HuginnConfig]
    clock: Callable[[], float]
    cache: dict[
        tuple[RunOrigin, tuple[tuple[str, str], ...]],
        tuple[float, dict[str, Tool]],
    ]

    def __init__(
        self,
        sources: Callable[[], Sequence[ToolSource]],
        config: Callable[[], HuginnConfig],
        *,
        clock: Callable[[], float] = time.monotonic,
        identities: Callable[[], IdentityResolutionServiceContract | None] = (
            lambda: None
        ),
    ) -> None:
        self.identities = identities
        self.sources = sources
        self.config = config
        self.clock = clock
        self.cache = {}

    async def _tools(self, origin: RunOrigin) -> dict[str, Tool]:
        now = self.clock()
        self.cache = {
            key: entry
            for key, entry in self.cache.items()
            if now - entry[0] < TOOLS_TTL
        }
        # Read the identity first, so a cached tool set never outlives its ownership.
        origin, exclusive = await IdentityResolutionServiceContract.reload(
            self.identities(),
            origin,
        )
        if (cached := self.cache.get((origin, exclusive))) is not None:
            return cached[1]
        tools = await self._collect(origin, exclusive)
        self.cache[origin, exclusive] = (now, tools)
        return tools

    async def _collect(
        self,
        origin: RunOrigin,
        exclusive: tuple[tuple[str, str], ...],
    ) -> dict[str, Tool]:
        agent = self.config().section(AGENTS).root.get(origin.agent)
        if agent is None:
            return {}
        scope = TurnScope(
            vars=agent.vars,
            run_id=origin.run_id,
            worker=True,
            worker_attempt=origin.worker_attempt,
            run_depth=origin.depth,
            actor=origin.actor,
            agent=origin.agent,
            channel=origin.channel,
            chat=origin.chat,
            message_id=origin.message_id,
            account=origin.account,
            handle=origin.handle,
            display_name=origin.display_name,
            memory_scope=origin.memory_scope,
            bindings=origin.bindings,
            exclusive_bindings=exclusive,
        )
        tools = dict[str, Tool]()
        for source in self.sources():
            harvest = await source.collect(agent, scope)
            for name, tool in harvest.tools:
                # NOTE: the harness names the server, so tools keep bare names; the first wins
                if isinstance(tool, MCPTool):
                    tools.setdefault(tool.tool, tool)
                elif tool.name in LENT:
                    tools.setdefault(name, tool)
        return tools

    @override
    async def list(self, origin: RunOrigin) -> tuple[WorkerTool, ...]:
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
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        tool = (await self._tools(origin)).get(name)
        if tool is None:
            raise UnknownWorkerToolError(f'unknown tool {name!r}')
        output = await tool.invoke(json.dumps(dict(arguments)))
        return output if isinstance(output, str) else output.text
