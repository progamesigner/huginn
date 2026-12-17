import asyncio
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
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
from app.contracts.runs import LocalRunsContract, RunOrigin, RunSteer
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

    def __init__(self, runs: LocalRunsContract, run: UUID) -> None:
        self.runs = runs
        self.run = run

    @override
    async def take(self) -> Sequence[RunSteer]:
        return await self.runs.take_steers(self.run)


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


class ToolSource(ABC):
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
    ) -> TranscriptExecution: ...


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


class HookSource(ABC):
    @abstractmethod
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> HookHarvest: ...


class HookRegistry:
    def __init__(self, collect: Callable[[], Iterable[HookSource]] = tuple) -> None:
        self.collect = collect

    def sources(self) -> tuple[HookSource, ...]:
        return tuple(self.collect())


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
