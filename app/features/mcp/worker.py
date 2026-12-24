import asyncio
import json
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import override

from pydantic import JsonValue

from app.contracts.runs import (
    HARNESS_TOOLS,
    RunOrigin,
    WorkerTool,
    WorkerToolsContract,
)
from app.core.config.registry import HuginnConfig
from app.core.config.types import ScalarValue
from app.features.agents.config import AGENTS
from app.features.agents.contracts import (
    EventHooks,
    GuardedTool,
    Tool,
    ToolCall,
    ToolGate,
    ToolIdentity,
    ToolOutput,
    ToolSource,
    identify,
)
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.identities.contracts import IdentityResolutionServiceContract

from .bridge import MCPTool, namespaced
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
        'tasks',
        'create_callback',
    },
)
# NOTE: names a remote server never takes, whether or not the agent has the built-in
_RESERVED = (
    LENT
    | HARNESS_TOOLS
    | {'notify', 'agent', 'skill', 'update_brief', 'config_documents'}
)


class _Harness(Tool):
    """A tool the runner's server answers itself, described for the gate."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.description = ''

    @override
    async def invoke(self, arguments: str) -> ToolOutput:
        raise NotImplementedError

    @override
    def schema(self) -> JsonValue:
        return {}


def _scope(
    origin: RunOrigin,
    vars: dict[str, ScalarValue],
    exclusive: tuple[tuple[str, str], ...],
) -> TurnScope:
    return TurnScope(
        vars=vars,
        run_id=origin.run_id,
        run_claim=origin.run_claim,
        worker=True,
        worker_attempt=origin.worker_attempt,
        run_depth=origin.depth,
        actor=origin.actor,
        agent=origin.agent,
        channel=origin.channel,
        chat=origin.chat,
        thread_key=origin.thread_key,
        message_id=origin.message_id,
        account=origin.account,
        handle=origin.handle,
        display_name=origin.display_name,
        memory_scope=origin.memory_scope,
        bindings=origin.bindings,
        exclusive_bindings=exclusive,
        denied_tools=frozenset(origin.denied_tools),
        participants=origin.participants,
    )


def _denied(origin: RunOrigin, identities: Sequence[ToolIdentity]) -> bool:
    return any(
        (
            identity.tool
            if identity.server is None
            else namespaced(identity.server, identity.tool)
        )
        in origin.denied_tools
        for identity in identities
    )


class WorkerTools(WorkerToolsContract):
    """The agent's own tools for a run it queued, built exactly as for its turns."""

    sources: Callable[[], Sequence[ToolSource]]
    config: Callable[[], HuginnConfig]
    gate: Callable[[], ToolGate | None]
    reserved: Callable[[], frozenset[str]]
    hooks: Callable[[], EventHooks | None]
    clock: Callable[[], float]
    cache: dict[
        tuple[RunOrigin, tuple[tuple[str, str], ...]],
        tuple[float, dict[str, Tool]],
    ]

    def __init__(
        self,
        sources: Callable[[], Sequence[ToolSource]],
        config: Callable[[], HuginnConfig],
        gate: Callable[[], ToolGate | None] = lambda: None,
        *,
        reserved: Callable[[], frozenset[str]] = frozenset,
        hooks: Callable[[], EventHooks | None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
        identities: Callable[[], IdentityResolutionServiceContract | None] = (
            lambda: None
        ),
    ) -> None:
        self.identities = identities
        self.sources = sources
        self.config = config
        self.gate = gate
        self.reserved = reserved
        self.hooks = hooks
        self.clock = clock
        self.cache = {}

    async def _current(self, origin: RunOrigin) -> tuple[RunOrigin, TurnScope]:
        origin, exclusive = await IdentityResolutionServiceContract.reload(
            self.identities(),
            origin,
        )
        agent = self.config().section(AGENTS).root.get(origin.agent)
        return origin, _scope(origin, agent.vars if agent else {}, exclusive)

    async def _tools(self, origin: RunOrigin, scope: TurnScope) -> dict[str, Tool]:
        now = self.clock()
        self.cache = {
            key: entry
            for key, entry in self.cache.items()
            if now - entry[0] < TOOLS_TTL
        }
        # NOTE: keyed by today's identity, so a tool set never outlives its ownership
        key = origin, scope.exclusive_bindings
        if (cached := self.cache.get(key)) is not None:
            return cached[1]
        tools = await self._collect(scope)
        self.cache[key] = (now, tools)
        return tools

    async def _collect(self, scope: TurnScope) -> dict[str, Tool]:
        agent = self.config().section(AGENTS).root.get(scope.agent)
        if agent is None:
            return {}
        builtins = dict[str, Tool]()
        remote = list[MCPTool]()
        for source in self.sources():
            harvest = await source.collect(agent, scope)
            for name, tool in harvest.tools:
                if isinstance(tool, MCPTool):
                    remote.append(tool)
                elif tool.name in LENT:
                    builtins.setdefault(name, tool)
        reserved = _RESERVED | builtins.keys() | self.reserved()
        counts = Counter(tool.tool for tool in remote if tool.added_server is None)
        tools = dict(builtins)
        for tool in remote:
            # NOTE: a bare name only while it can mean one thing and no built-in
            shared = (
                tool.added_server is not None
                or counts[tool.tool] > 1
                or tool.tool in reserved
                or tool.tool.startswith('mcp__')
            )
            tools.setdefault(tool.name if shared else tool.tool, tool)
        return tools

    def _guarded(self, scope: TurnScope, name: str, tool: Tool) -> Tool:
        gate, hooks = self.gate(), self.hooks()
        if gate is None and hooks is None:
            return tool
        return GuardedTool(name, tool, gate, scope, hooks)

    async def _may_list(
        self,
        origin: RunOrigin,
        scope: TurnScope,
        name: str,
        tool: Tool,
    ) -> bool:
        identities = identify(name, tool)
        if _denied(origin, identities):
            return False
        gate = self.gate()
        return gate is None or await gate.decide(identities, scope) != 'deny'

    @override
    async def list(self, origin: RunOrigin) -> tuple[WorkerTool, ...]:
        listed = list[WorkerTool]()
        origin, scope = await self._current(origin)
        for name, tool in (await self._tools(origin, scope)).items():
            if not await self._may_list(origin, scope, name, tool):
                continue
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
        origin, scope = await self._current(origin)
        tool = (await self._tools(origin, scope)).get(name)
        if tool is None or _denied(origin, identify(name, tool)):
            raise UnknownWorkerToolError(f'unknown tool {name!r}')
        output = await self._guarded(scope, name, tool).invoke(
            json.dumps(dict(arguments)),
        )
        return output if isinstance(output, str) else output.text

    @override
    async def has(self, origin: RunOrigin, name: str) -> bool:
        return name in await self._tools(*await self._current(origin))

    @override
    async def offered(self, origin: RunOrigin, name: str) -> bool:
        return await self._may_list(*await self._current(origin), name, _Harness(name))

    @override
    async def admit(
        self,
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> None:
        tool = _Harness(name)
        if _denied(origin, identify(name, tool)):
            raise ToolRefusedError(
                f'tool {name!r} is denied by the permission policy',
            )
        encoded = json.dumps(dict(arguments))
        _, scope = await self._current(origin)
        if (hooks := self.hooks()) is not None:
            reason = await hooks.before_tool(identify(name, tool), encoded, scope)
            if reason is not None:
                raise ToolRefusedError(reason)
        if (gate := self.gate()) is not None:
            await gate.admit(ToolCall(name, tool, encoded, scope))

    @override
    async def finished(
        self,
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
        result: str,
        error: bool,
    ) -> None:
        if (hooks := self.hooks()) is not None:
            [current] = await asyncio.gather(
                self._current(origin),
                return_exceptions=True,
            )
            if isinstance(current, BaseException):
                if not isinstance(current, Exception):
                    raise current
                # NOTE: the tool ran, so the operator's hooks still hear of it
                current = origin, _scope(origin, {}, ())
            hooks.after_tool(
                identify(name, _Harness(name)),
                json.dumps(dict(arguments)),
                result,
                error,
                current[1],
            )
