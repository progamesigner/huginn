import asyncio
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, cast, override
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ChannelReplyContract, ReplyArtifact, ToolPhase
from app.contracts.notices import Notice
from app.contracts.runs import LocalRunsContract, RunClaim, RunOrigin, RunSteer
from app.contracts.workflows import WorkflowBudget, WorkflowStart
from lib.llm import Message, ModelRef, ToolCallSegment, ToolResultSegment

from .config import AgentConfig
from .entities import (
    RoutingContext,
    RoutingHistory,
    RoutingPolicy,
    RoutingTurn,
    TranscriptExecution,
    TranscriptOutput,
    TurnBudget,
    TurnOutput,
    TurnPlan,
    TurnPrompt,
    TurnRequest,
    TurnScope,
)
from .exceptions import ToolRefusedError

type NamedTool = tuple[str, Tool]
type ToolOutput = str | ToolResult
type ToolSourceCollector = Callable[[], Iterable[ToolSource]]


# NOTE: the model reads `text` alone; the artifacts go to the reader beside it
@dataclass(frozen=True)
class ToolResult:
    text: str
    artifacts: tuple[ReplyArtifact, ...] = ()


class GuidanceSource(Protocol):
    async def take(self) -> Sequence[RunSteer]:
        """Guidance given since the last call, oldest first; taking it consumes it."""
        ...


# NOTE: set by whoever runs the turn for a run that can be steered; subagents clear it
_GUIDANCE = ContextVar[GuidanceSource | None]('agent_guidance', default=None)


def current_guidance() -> GuidanceSource | None:
    return _GUIDANCE.get()


@contextmanager
def guided(source: GuidanceSource | None) -> Generator[None]:
    token = _GUIDANCE.set(source)
    try:
        yield
    finally:
        _GUIDANCE.reset(token)


class RunGuidance(GuidanceSource):
    """The steers sent to a run, read by its turn before each model call."""

    def __init__(self, runs: LocalRunsContract, claim: RunClaim) -> None:
        self.runs = runs
        self.claim = claim

    @override
    async def take(self) -> Sequence[RunSteer]:
        return await self.runs.take_steers(self.claim)


class TurnStream(Protocol):
    async def on_artifact(self, artifact: ReplyArtifact) -> None: ...

    async def on_routed(self, agent: str) -> None: ...

    async def on_text(self, fragment: str) -> None: ...

    async def on_tool(self, name: str, phase: ToolPhase) -> None: ...


class ToolParams(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Tool(ABC):
    name: str
    description: str
    execution_policy: Literal['ordinary', 'delegation'] = 'ordinary'
    writes_brief: bool = False
    inherits_to_child: bool = True
    # NOTE: the URL and definition digest of a server that huginn.yaml does not name
    added_server: tuple[str, str] | None = None

    @abstractmethod
    async def invoke(self, arguments: str) -> ToolOutput: ...

    @abstractmethod
    def schema(self) -> JsonValue: ...


class TypedTool[P: ToolParams](Tool):
    params: type[P]

    @abstractmethod
    async def run(self, params: P) -> ToolOutput: ...

    @override
    async def invoke(self, arguments: str) -> ToolOutput:
        return await self.run(self.params.model_validate_json(arguments))

    @override
    def schema(self) -> JsonValue:
        return cast(JsonValue, self.params.model_json_schema())


@dataclass(frozen=True)
class ToolHarvest:
    tools: tuple[NamedTool, ...] = ()
    unreachable: tuple[str, ...] = ()
    context: tuple[str, ...] = ()


# NOTE: a built-in has no server; rules never compare the joined `mcp__server__tool` string
@dataclass(frozen=True)
class ToolIdentity:
    server: str | None
    tool: str


def identify(name: str, tool: Tool) -> tuple[ToolIdentity, ...]:
    """Who a tool is: its server and remote name, or its built-in name and alias."""
    server = getattr(tool, 'server', None)
    if isinstance(server, str):
        return (ToolIdentity(server, str(getattr(tool, 'tool', tool.name))),)
    return tuple(
        dict.fromkeys((ToolIdentity(None, tool.name), ToolIdentity(None, name))),
    )


type ToolAction = Literal['allow', 'ask', 'deny']


@dataclass(frozen=True)
class ToolCall:
    name: str
    tool: Tool
    arguments: str
    scope: TurnScope


class ToolGate(ABC):
    """The one check every tool call passes: turns, subagents, runners and workflows."""

    @abstractmethod
    async def decide(
        self,
        identities: Sequence[ToolIdentity],
        scope: TurnScope,
    ) -> ToolAction: ...

    @abstractmethod
    async def admit(self, call: ToolCall) -> None:
        """Return when the call may run now; raise ToolRefusedError when it may not."""


class GuardedTool(Tool):
    """A tool whose every call passes the gate and the tool hooks."""

    def __init__(
        self,
        name: str,
        tool: Tool,
        gate: ToolGate | None,
        scope: TurnScope,
        hooks: EventHooks | None = None,
    ) -> None:
        self.name = tool.name
        self.description = tool.description
        self.execution_policy = tool.execution_policy
        self.writes_brief = tool.writes_brief
        self.inherits_to_child = tool.inherits_to_child
        self.exposed = name
        self.tool = tool
        self.gate = gate
        self.scope = scope
        self.hooks = hooks

    @override
    async def invoke(self, arguments: str) -> ToolOutput:
        identities = identify(self.exposed, self.tool)
        # NOTE: hooks see a call before a person is asked, and never a denied one
        if self.hooks is not None and (
            self.gate is None
            or await self.gate.decide(identities, self.scope) != 'deny'
        ):
            reason = await self.hooks.before_tool(identities, arguments, self.scope)
            if reason is not None:
                raise ToolRefusedError(reason)
        if self.gate is not None:
            await self.gate.admit(
                ToolCall(self.exposed, self.tool, arguments, self.scope),
            )
        if self.hooks is None:
            return await self.tool.invoke(arguments)
        result, error = 'the call did not finish', True
        try:
            output = await self.tool.invoke(arguments)
            result = output if isinstance(output, str) else output.text
            error = False
            return output
        finally:
            self.hooks.after_tool(identities, arguments, result, error, self.scope)

    @override
    def schema(self) -> JsonValue:
        return self.tool.schema()


class ToolSource(ABC):
    discussion_source: bool = False

    @abstractmethod
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest: ...


class ToolRecorder(Protocol):
    async def __call__(
        self,
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None: ...


class TranscriptServiceContract(ABC):
    def routing_samples(
        self,
        channel: str,
        since: datetime,
        history_turns: int,
    ) -> AsyncIterator[RoutingHistory]:
        raise NotImplementedError('this transcript store cannot export routing samples')

    async def recent_turns(
        self,
        channel: str,
        chat: str,
        limit: int,
        *,
        conversation_id: UUID | None = None,
        thread_key: str = '',
    ) -> tuple[tuple[RoutingTurn, ...], str | None]:
        return (), None

    @abstractmethod
    async def history(
        self,
        channel: str,
        chat: str,
    ) -> tuple[Message, ...]: ...

    @abstractmethod
    async def document_blobs(self, channel: str, chat: str) -> frozenset[str]: ...

    @abstractmethod
    async def start(
        self,
        request: TurnRequest,
        agent: str,
        *,
        origin: RunOrigin,
        timeout_s: int,
        runs: LocalRunsContract | None = None,
        session: AsyncSession | None = None,
        route: Callable[[RoutingContext], Awaitable[tuple[RunOrigin, int]]]
        | None = None,
    ) -> TranscriptExecution: ...

    @abstractmethod
    async def notice(self, request: TurnRequest, notice: Notice) -> None: ...

    @abstractmethod
    async def output(
        self,
        execution: TranscriptExecution,
        agent: str,
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
        *,
        complete: bool = True,
    ) -> TranscriptOutput: ...

    async def tool_events(
        self,
        execution: TranscriptExecution,
        agent: str,
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        raise NotImplementedError('this transcript store cannot record tool events')

    async def delivered(
        self,
        channel: str,
        chat: str,
        event_id: UUID,
        agent: str,
        messages: Sequence[str],
    ) -> None:
        return None

    @abstractmethod
    async def prepare(
        self,
        execution: TranscriptExecution,
        agent: str,
        ref: ModelRef,
        *,
        compact: bool = True,
    ) -> TranscriptExecution:
        """Read the history, first summarizing one that grew too long if `compact`."""


class TurnServiceContract(ABC):
    async def plan(self, request: TurnRequest) -> TurnPlan:
        raise NotImplementedError('HTTP execution planning is unavailable')

    @abstractmethod
    async def handle(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
    ) -> None: ...


class ToolSourceRegistry:
    collect: ToolSourceCollector

    # NOTE: sources are collected per turn, so each one sees the config of the moment
    def __init__(self, collect: ToolSourceCollector = tuple) -> None:
        self.collect = collect

    def sources(self) -> tuple[ToolSource, ...]:
        return tuple(self.collect())


@dataclass(frozen=True)
class HookHarvest:
    content: str | None = None
    unreachable: tuple[str, ...] = ()
    # NOTE: already marked as external content; never part of the instructions
    external: tuple[str, ...] = ()


class EventHooks(ABC):
    """Hooks on what a turn does; the after events never fail or delay it."""

    @abstractmethod
    async def before_tool(
        self,
        identities: Sequence[ToolIdentity],
        arguments: str,
        scope: TurnScope,
    ) -> str | None:
        """The reason this call is blocked, or None."""

    @abstractmethod
    def after_tool(
        self,
        identities: Sequence[ToolIdentity],
        arguments: str,
        result: str,
        error: bool,
        scope: TurnScope,
    ) -> None: ...

    @abstractmethod
    def after_reply(self, reply: str, scope: TurnScope) -> None: ...


class HookSource(ABC):
    @abstractmethod
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> HookHarvest: ...


class HookRegistry:
    def __init__(self, collect: Callable[[], Iterable[HookSource]] = tuple) -> None:
        self.collect = collect

    def sources(self) -> tuple[HookSource, ...]:
        return tuple(self.collect())


# NOTE: the smallest output limit every provider accepts
_LEAST_OUTPUT = 16


class SharedBudget:
    """What every model and tool call of one workflow turn may still spend together."""

    def __init__(self, limits: WorkflowBudget) -> None:
        self.llm_calls = limits.llm_calls
        self.tool_calls = limits.tool_calls
        self.tokens = limits.tokens
        self.completion_tokens = limits.completion_tokens
        self.exhausted = limits.tokens < 1
        self.held = 0
        self.running = 0
        self.settled = asyncio.Event()

    def remaining(self) -> WorkflowBudget:
        return WorkflowBudget(
            llm_calls=self.llm_calls,
            tool_calls=self.tool_calls,
            tokens=self.tokens,
            completion_tokens=self.completion_tokens,
        )

    async def reserve(self, prompt: int, limit: int | None) -> int | None:
        """Hold one model call and return its output limit, or None if it cannot fit.

        Only requests in flight hold tokens and each of them settles, so a wait for
        one always ends.
        """
        wanted = limit or self.completion_tokens
        while self.llm_calls > 0 and self.tokens > 0:
            room = self.tokens - self.held - prompt
            alone = self.running == 0
            if room >= wanted or (alone and room >= min(wanted, _LEAST_OUTPUT)):
                output = min(wanted, room)
                self.llm_calls -= 1
                self.running += 1
                self.held += prompt + output
                return output
            if alone:
                break
            await self.settled.wait()
        self.exhausted = True
        return None

    def settle(self, held: int, used: int) -> None:
        self.running -= 1
        self.held -= held
        self.tokens -= used
        if self.tokens < 1:
            self.exhausted = True
        self.settled.set()
        self.settled = asyncio.Event()

    def take_tool_calls(self, count: int) -> bool:
        if self.tool_calls < count or self.tokens < 1:
            self.exhausted = True
            return False
        self.tool_calls -= count
        return True


@dataclass
class ExecutionContext:
    deadline: float
    semaphore: asyncio.Semaphore
    scope: TurnScope
    model: ModelRef
    budget: TurnBudget
    max_completion_tokens: int | None
    tools: dict[str, Tool]
    depth: int = 0
    recorder: ToolRecorder | None = None
    user_messages: tuple[TurnPrompt, ...] = ()
    shared_budget: SharedBudget | None = None
    refused: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SubagentDefinition:
    name: str
    source: str
    instructions: str
    model: str | None = None
    tools: tuple[str, ...] | None = None
    max_iterations: int | None = None
    max_completion_tokens: int | None = None
    turn_timeout: float | None = None
    # NOTE: written in huginn.yaml; `source` cannot tell, any asset source may be `config`
    configured: bool = False


class SubagentStream(TurnStream):
    # Children stay silent; only their files reach the parent turn.
    def __init__(self) -> None:
        self.artifacts = list[ReplyArtifact]()

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        self.artifacts.append(artifact)

    @override
    async def on_routed(self, agent: str) -> None:
        pass

    @override
    async def on_text(self, fragment: str) -> None:
        pass

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass


class SubagentServiceContract(ABC):
    @abstractmethod
    async def execute(
        self,
        definition: SubagentDefinition,
        task: str,
        context: ExecutionContext,
        stream: TurnStream | None = None,
    ) -> TurnOutput: ...


class DelegationTool[P: ToolParams](TypedTool[P]):
    execution_policy = 'delegation'

    @abstractmethod
    async def snapshot(self, names: Sequence[str]) -> Mapping[str, SubagentDefinition]:
        """Read these subagents once and serve workflow steps from the copies.

        Afterwards a call takes `{name, task, tools}`, grants only the tools it lists
        and fails when no final answer came back. Unavailable names are left out.
        """


class WorkflowSteps(ABC):
    """What a workflow may do in the turn that runs it."""

    # NOTE: the tools of the turn that a step may list
    tools: frozenset[str]

    @abstractmethod
    async def definitions(
        self,
        names: Sequence[str],
    ) -> Mapping[str, SubagentDefinition]: ...

    @abstractmethod
    async def notify(self, notice: Notice) -> None: ...

    @abstractmethod
    async def step(
        self,
        agent: str,
        task: str,
        tools: tuple[str, ...],
    ) -> ToolResultSegment:
        """Delegate one step as an ordinary tool call; `error` when it has no answer."""


class WorkflowServiceContract(ABC):
    @abstractmethod
    async def run(
        self,
        workflow: WorkflowStart,
        context: ExecutionContext,
        steps: WorkflowSteps,
    ) -> TurnOutput: ...


@dataclass(frozen=True)
class CommandInfo:
    name: str
    description: str


class ScopedCommandsServiceContract(ABC):
    @abstractmethod
    def enabled(self, policy: RoutingPolicy) -> bool: ...

    @abstractmethod
    async def inventory(self, request: TurnRequest) -> tuple[CommandInfo, ...]: ...

    @abstractmethod
    async def resolve(self, request: TurnRequest) -> TurnRequest: ...


class ExecutionAccess:
    # Runtime state is supplied by the runner, independently of persistent identity.
    @staticmethod
    def current() -> ExecutionContext | None:
        from .execution import current_execution

        return current_execution()
