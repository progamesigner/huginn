import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from operator import not_
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundMessage, ReplyArtifact, TurnEnding

# NOTE: the first segment owns the executor; remaining segments name its harness and account
EXECUTOR_PATTERN = r'^[^/\s]+(?:/[^/\s]+){2,}$'

type Executor = Annotated[str, Field(pattern=EXECUTOR_PATTERN, max_length=200)]

# NOTE: tools the runner's server answers itself; no server or built-in takes these names
NOTIFY_TOOL = 'notify_user'
SCHEDULES_TOOL = 'schedules'
HARNESS_TOOLS = frozenset({NOTIFY_TOOL, SCHEDULES_TOOL})


class ExecutorSelection(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    executor: Executor
    model: Annotated[str | None, Field(min_length=1)] = None


type ExecutorTarget = Executor | ExecutorSelection


# NOTE: how long a dead worker keeps a chat turn, a scheduled or runner's run, a delivery
TURN_LEASE = timedelta(seconds=30)
RUN_LEASE = timedelta(seconds=90)
DELIVERY_LEASE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class RunClaim:
    """One worker's hold on a run; only starting or taking over a run makes one."""

    run: UUID
    # NOTE: random steps keep a claim that a PostgreSQL crash undid from sharing its number
    number: int


class RunOrigin(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    discussion: bool = Field(default=False, exclude=True)
    conversation_id: UUID | None = None
    interaction_id: UUID | None = None
    trigger_schedule_id: UUID | None = None

    run_id: UUID | None = None
    worker_attempt: int | None = Field(default=None, exclude=True)
    # NOTE: the claim on `run_id` that acts here; what outlives the claim does not store it
    run_claim: RunClaim | None = Field(default=None, exclude=True)
    depth: Annotated[int, Field(ge=0, le=5)] = 0

    agent: str
    actor: str
    channel: str
    chat: str
    message_id: str | None = None
    account: str | None = None
    handle: str | None = None
    display_name: str | None = None
    language_code: str | None = None
    memory_scope: str | None = None
    bindings: tuple[tuple[str, str, str], ...] = ()
    # NOTE: v0.15 refuses unknown fields, so these are stored only when they say something
    # The creator's tool denials; runs stored before this field have none.
    denied_tools: tuple[str, ...] = Field(default=(), exclude_if=not_)
    # NOTE: every account in the turn that queued this, so their documents all apply
    participants: tuple[str, ...] = Field(default=(), exclude_if=not_)
    # NOTE: the topic of the chat; empty for a chat without topics
    thread_key: str = Field(default='', exclude_if=not_)


class WorkerTool(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    name: str
    description: str
    input_schema: dict[str, JsonValue]


class WorkerToolsContract(ABC):
    @abstractmethod
    async def list(
        self,
        origin: RunOrigin,
    ) -> tuple[WorkerTool, ...]: ...

    @abstractmethod
    async def call(
        self,
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> str: ...

    @abstractmethod
    async def has(self, origin: RunOrigin, name: str) -> bool:
        """Whether the agent's own tools hold the name, denied or not."""

    @abstractmethod
    async def offered(self, origin: RunOrigin, name: str) -> bool:
        """Whether a tool the harness itself serves may be listed."""

    @abstractmethod
    async def admit(
        self,
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> None:
        """Pass a harness tool's call through the permission gate."""

    @abstractmethod
    async def finished(
        self,
        origin: RunOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
        result: str,
        error: bool,
    ) -> None:
        """Tell the hooks a harness tool ran; `admit` came first."""


class RunStreamContract(ABC):
    """Where a run's progress goes, for the readers of its conversation to follow."""

    @abstractmethod
    async def read(
        self,
        stream: str,
        owner: str,
        after: int,
        limit: int,
    ) -> RunStreamSnapshot | None: ...

    @abstractmethod
    async def append(
        self,
        stream: str,
        owner: str,
        frames: Sequence[RunFrame],
        ending: RunEnding | None = None,
    ) -> int:
        """Add frames in order, opening the stream first when it is missing or lapsed.

        Answers how many leading frames were kept; it stops at the first it could not.
        A stream that ended keeps its ending, so frames after it are dropped and counted.
        """

    @abstractmethod
    async def recent(
        self,
        stream: str,
        owner: str,
        limit: int,
    ) -> tuple[RunFrame, ...]:
        """The stream's last frames, oldest first; none when it is gone or not owner's."""

    @abstractmethod
    async def keep(self, stream: str, owner: str) -> None:
        """Open a run's stream, or keep it open; one that ended stays ended."""


class RunSteer(BaseModel):
    """An instruction given to a running run, and the account of whoever gave it."""

    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    text: str
    account: UUID | None = None


class DelegatedTurn(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    text: str
    model: str | None = None
    run_id: UUID | None = None
    attempt: int | None = None
    external_session_id: str | None = None
    # NOTE: timeout when the turn ran out of time, cancelled when the chat stopped it
    ending: TurnEnding = 'complete'
    # NOTE: the executor that answered, which need not be the first preference
    executor: str | None = None
    artifacts: tuple[ReplyArtifact, ...] = ()


class DelegatedTurnError(Exception):
    """The remote agent failed the turn; the message is safe to show the person."""


# NOTE: not frozen: raising sets __traceback__, which a frozen dataclass refuses
@dataclass
class RunnerUnavailableError(Exception):
    """No executor took the turn: all were resting, or none claimed it in time."""

    reason: str
    # NOTE: when the first executor comes back, if a rate limit said so
    retry_at: datetime | None = None


# NOTE: a file the chat sent with the turn; the runner fetches it as one of the run's inputs
class RunFile(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    mime: str
    data: bytes
    name: str | None = None


class TurnDelegateContract(ABC):
    @abstractmethod
    async def run(
        self,
        origin: RunOrigin,
        executors: Sequence[ExecutorTarget],
        prompt: str,
        *,
        instructions: str | None,
        history: str = '',
        first_seq: int | None = None,
        summary_seq: int | None = None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
        files: Sequence[RunFile] = (),
        guidance: Callable[[], Awaitable[Sequence[RunSteer]]] | None = None,
        on_run: Callable[[UUID], Awaitable[None]] | None = None,
        isolated: bool = False,
        group: bool = False,
    ) -> DelegatedTurn:
        """The runner's answer; `guidance` yields steers given to an outer run meanwhile.

        `on_run` hears the id of the run once it is queued. An `isolated` turn gets a
        workspace and session of its own, so it neither waits for the chat's nor joins it.
        In a `group` the prompt names who sent each message.
        """


# NOTE: the anchor kind of a run's progress message; its context names the run
ANCHOR = 'run_progress'


class RunControlContract(ABC):
    """What a chat may do to one run it started while its own turn is still busy."""

    @abstractmethod
    async def cancel(
        self,
        channel: str,
        chat: str,
        run: UUID,
    ) -> None:
        """Cancel just this run of the chat, unless it has ended."""

    @abstractmethod
    async def steer(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        account: UUID | None = None,
        *,
        steer_id: UUID | None = None,
    ) -> bool:
        """Hand a running run of the chat more guidance; False once it has ended."""

    @abstractmethod
    async def follow_up(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        *,
        account: UUID,
        message_id: str,
    ) -> bool:
        """Queue the next run of the ended run's task; False when there is none to carry on."""


# NOTE: its `queued`, `finished` and `cancelled` notices wake whoever waits for a run
RUN_CHANNEL = 'huginn_runs'

# NOTE: the error of a run that no person ended and no failure of its own
STOPPED = 'Huginn stopped before the turn ended'

type LocalOutcome = Literal['succeeded', 'failed', 'cancelled']


class Interruption(BaseModel):
    """How far a turn got before its process stopped, and the runs still working for it."""

    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    progress: Literal['untouched', 'acted', 'answered']
    delegated: tuple[UUID, ...] = ()
    # NOTE: tools it had called without learning what came of them
    unfinished: tuple[str, ...] = ()
    # NOTE: the question whose answer the turn was working on
    interaction: UUID | None = None


class LocalRunsContract(ABC):
    """The runs Huginn answers in its own process, such as a turn a person asked for."""

    @abstractmethod
    async def start(
        self,
        origin: RunOrigin,
        prompt: str,
        *,
        source: str,
        timeout_s: int,
        session: AsyncSession | None = None,
    ) -> RunClaim:
        """Record a running run for the turn and answer the claim on it.

        With a claim in `origin`, the turn works inside that one and ends with it.
        """

    @abstractmethod
    async def take_steers(self, claim: RunClaim) -> Sequence[RunSteer]:
        """The run's unread steers, oldest first, marked read as they are handed out."""

    @abstractmethod
    async def cancelled(self, run: UUID) -> bool: ...

    async def prevent_replay(self, claim: RunClaim) -> None:
        """Commit the last allowed attempt before performing external work."""
        raise NotImplementedError('This run store cannot prevent replay')

    @abstractmethod
    async def hold(self, claim: RunClaim, *, durable: bool = False) -> bool:
        """Renew the lease of a turn `start` began; False once it was stopped or ended.

        A crash of PostgreSQL may take the renewal back. A `durable` one also puts the
        claim itself on disk, for a turn that reaches outside before it starts.
        """

    @abstractmethod
    def stopping(self) -> asyncio.Event:
        """Set when some run is cancelled, here or in another process."""

    @abstractmethod
    async def finish(
        self,
        claim: RunClaim,
        outcome: LocalOutcome,
        error: str | None = None,
    ) -> None:
        """End the run, unless another worker has it; one cancelled stays cancelled."""

    @abstractmethod
    async def interrupted(
        self,
        channel: str,
        chat: str,
        message: str,
        interaction: UUID | None = None,
    ) -> Interruption:
        """End the turn a stopped process left for the message, and say how far it got."""


class CardQueueContract(ABC):
    @abstractmethod
    async def answer(
        self,
        session: AsyncSession,
        message: InboundMessage,
        agent: str,
        conversation: UUID | None,
        task: UUID | None,
        account: UUID | None,
        claim: RunClaim | None,
    ) -> None: ...

    @abstractmethod
    async def enqueue_card(
        self,
        session: AsyncSession,
        chat: UUID,
        origin: RunOrigin,
        prompt: str,
        task: UUID | None,
    ) -> None: ...


class ScheduledTurnContract(ABC):
    @abstractmethod
    def enabled(self) -> bool: ...

    @abstractmethod
    def accepts(self, agent: str) -> bool: ...

    @abstractmethod
    async def answer(
        self,
        claim: RunClaim,
        prompt: str,
        origin: RunOrigin,
    ) -> None:
        """Answer as the claimed run beside the chat, which may go on talking meanwhile."""


class RunDeliveryContract(ABC):
    @abstractmethod
    async def status(self, session: AsyncSession, run: UUID) -> str | None: ...


# NOTE: one server-sent event of a run; `event` names it the way chat turns do
@dataclass(frozen=True)
class RunCheckpoint:
    key: str
    sequence: int
    ttl_ms: int


class RunFrame(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    event: str
    data: dict[str, JsonValue]
    checkpoint: RunCheckpoint | None = Field(default=None, exclude=True)


type RunEnding = Literal['done', 'error', 'cancelled']


@dataclass(frozen=True)
class RunStreamSnapshot:
    state: str
    alive: bool
    count: int
    frames: tuple[str, ...]
    epoch: str = ''


@dataclass(frozen=True)
class QueuedTurn:
    claim: RunClaim
    source: str
    prompt: str
    origin: JsonValue
    abandoned: bool
    failures: int
    saved: str | None = None
    blocked: bool = False

    lease: timedelta = TURN_LEASE
    waited: timedelta = timedelta()
    payload: JsonValue = None


class ClaimGateContract(ABC):
    @abstractmethod
    def accepting(self) -> AbstractContextManager[None]:
        """Hold back this process's claims while a webhook queues input and answers."""


@dataclass(frozen=True)
class TurnSource:
    prefix: str
    enabled: Callable[[], bool]
    answer: Callable[[QueuedTurn], Coroutine[object, object, None]]
    # NOTE: only if `answer` commits synchronously before it reaches outside for this turn
    deferred: Callable[[QueuedTurn], bool] = lambda _: False
