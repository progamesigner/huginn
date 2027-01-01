import re
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.contracts.runs import ExecutorSelection, ExecutorTarget, RunOrigin
from app.core.executors import ExecutorChoices, executor_selection
from app.core.schema import AppEntity, AppValue
from app.features.blobs.entities import BlobKind

from .exceptions import InvalidRunError

type RunStatus = Literal[
    'queued',
    'running',
    'waiting_for_input',
    'succeeded',
    'failed',
    'cancelled',
]

type ScheduleStatus = Literal['active', 'cancelled', 'completed', 'paused']

type AttemptStatus = Literal[
    'running',
    'waiting_for_input',
    'succeeded',
    'failed',
    'lost',
    'timed_out',
]

# NOTE: the kind of a run that answers one chat turn, whoever or whatever asked
TURN = 'turn'
# NOTE: starts the creator of a turn that a schedule started beside the chat
SCHEDULED = 'schedule:'
KIND = re.compile(r'[a-z0-9._:-]{1,64}')
_EXCERPT = 80


def job_title(prompt: str) -> str:
    """What a notice calls the work: the first line of what it was asked to do."""
    line = prompt.strip().partition('\n')[0]
    return line if len(line) <= _EXCERPT else f'{line[: _EXCERPT - 1]}…'


def check_kind(kind: str) -> None:
    """Refuse a kind a caller may not queue: malformed, or the one chat turns keep."""
    if not KIND.fullmatch(kind):
        raise InvalidRunError(f'{kind!r} is not a run kind; use a-z, 0-9 and ._:-')
    if kind == TURN:
        raise InvalidRunError(f"'{TURN}' is kept for chat turns; name the work instead")


# NOTE: api runs are answered by Huginn itself; runner runs wait for a runner to claim
type RunRuntime = Literal['api', 'runner']

# NOTE: shared runs of one conversation reuse its workspace; isolated runs get their own
type SessionMode = Literal['shared', 'isolated']

# NOTE: rate_limited rests the executor, session_lost drops a stored session; others do neither
type FailureReason = Literal['rate_limited', 'session_lost']

# NOTE: what the origin chat hears when a run ends; success is quiet unless asked
type RunNotify = Literal['none', 'failure', 'finish']
RUN_NOTIFY = ('none', 'failure', 'finish')


# NOTE: a file the run may read; the runner fetches the bytes with its attempt token
class RunInput(AppEntity):
    blob: Annotated[UUID, Field()]
    mime: Annotated[str, Field()]
    size: Annotated[int, Field()]
    name: Annotated[str | None, Field()] = None


class Artifact(AppEntity):
    blob: Annotated[UUID, Field()]
    kind: Annotated[BlobKind, Field()]
    mime: Annotated[str, Field()]
    size: Annotated[int, Field()]
    name: Annotated[str | None, Field()] = None
    # NOTE: where the client that queued the run downloads it
    url: Annotated[str, Field()]


class Run(AppEntity):
    schedule_id: Annotated[UUID | None, Field(exclude=True)] = None
    agent: Annotated[str, Field(exclude=True)] = 'unknown'
    chat_id: Annotated[UUID | None, Field(exclude=True)] = None
    conversation_id: Annotated[UUID | None, Field(exclude=True)] = None
    id: Annotated[UUID, Field()]
    kind: Annotated[str, Field()]
    runtime: Annotated[RunRuntime, Field()] = 'runner'
    executors: Annotated[tuple[str | ExecutorSelection, ...], Field()]
    payload: Annotated[JsonValue, Field()]
    priority: Annotated[int, Field()] = 0
    timeout_s: Annotated[int, Field()]
    claim_timeout_s: Annotated[int, Field()] = 45
    # NOTE: a cancelled run keeps its running attempt until the runner reports
    status: Annotated[RunStatus, Field()]
    attempt: Annotated[int, Field()] = 0
    claim: Annotated[int, Field(exclude=True)] = 1
    max_attempts: Annotated[int, Field()]
    not_before: Annotated[datetime, Field()]
    expires_at: Annotated[datetime | None, Field()] = None
    idempotency_key: Annotated[str | None, Field()] = None
    created_by: Annotated[str, Field()]
    origin_channel: Annotated[str | None, Field()] = None
    origin_chat: Annotated[str | None, Field()] = None
    # NOTE: set when an agent or its turn queued the run, which borrows that agent's MCP tools
    origin_scope: Annotated[RunOrigin | None, Field()] = None
    notify: Annotated[RunNotify, Field()] = 'failure'
    session_mode: Annotated[SessionMode, Field()] = 'shared'
    # NOTE: the runner picks a worktree or directory by it; Huginn never reads it
    workspace_key: Annotated[str, Field()] = ''
    # NOTE: filled in for the runner that claims it; reads elsewhere leave it empty
    inputs: Annotated[tuple[RunInput, ...], Field()] = ()
    output: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field()] = None
    created_at: Annotated[datetime | None, Field()] = None
    finished_at: Annotated[datetime | None, Field()] = None


class Attempt(AppEntity):
    id: Annotated[UUID, Field()]
    run_id: Annotated[UUID, Field()]
    number: Annotated[int, Field()]
    runner: Annotated[str, Field()]
    executor: Annotated[str, Field()]
    model: Annotated[str | None, Field()] = None
    status: Annotated[AttemptStatus, Field()]
    lease_until: Annotated[datetime, Field()]
    deadline: Annotated[datetime, Field()]
    error: Annotated[str | None, Field()] = None
    # NOTE: v0.25 workers leave it empty, which reads as an ordinary failure
    reason: Annotated[FailureReason | None, Field(exclude=True)] = None
    started_at: Annotated[datetime | None, Field()] = None
    finished_at: Annotated[datetime | None, Field()] = None


class RunPage(AppEntity):
    runs: Annotated[tuple[Run, ...], Field()]
    # NOTE: opaque; pass it back as `cursor` for the next page, absent on the last one
    next_cursor: Annotated[str | None, Field()] = None


class ClaimedAttempt(AppEntity):
    attempt: Annotated[Attempt, Field()]
    run: Annotated[Run, Field()]
    # NOTE: shown once; only its hash is stored, and it dies with the attempt
    token: Annotated[str, Field()]


# NOTE: an instruction for a run already under way, delivered until the runner acks it
class Steer(AppEntity):
    id: Annotated[UUID, Field()]
    text: Annotated[str, Field()]
    created_at: Annotated[datetime, Field()]


class AnsweringModel(AppValue):
    provider: str
    model: str
    effort: str | None = None


class RunDetail(AppEntity):
    answering: AnsweringModel | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    run: Annotated[Run, Field()]
    attempts: Annotated[tuple[Attempt, ...], Field()]
    # NOTE: steers the run ended before taking, so a steer never vanishes without a trace
    unapplied: Annotated[tuple[Steer, ...], Field()] = ()


class Lease(AppEntity):
    lease_until: Annotated[datetime, Field()]
    cancelled: Annotated[bool, Field()]
    # NOTE: oldest first; repeated on every renewal until the runner lists it as consumed
    steers: Annotated[tuple[Steer, ...], Field()] = ()


# NOTE: what a runner may stream; each is shown to the run's readers under that name
type RunEventName = Literal[
    'delta',
    'progress',
    'tool',
    'segment',
    'reaction',
    'attachment',
]


class RunEvent(AppValue):
    # NOTE: counts from 1 within an attempt; one already delivered is dropped
    seq: Annotated[int, Field(ge=1)]
    event: Annotated[RunEventName, Field()]
    data: Annotated[dict[str, JsonValue], Field(default_factory=dict)]


class Published(AppEntity):
    # NOTE: the runner may forget every event up to here
    accepted: Annotated[int, Field()]


class Outcome(AppEntity):
    attempt: Annotated[AttemptStatus, Field()]
    run: Annotated[RunStatus, Field()]


class RunScope(AppValue):
    job_turn: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    creator: Annotated[str, Field()]
    # None permits all executors. An empty set blocks creation.
    executors: Annotated[frozenset[str] | None, Field()]
    executor_models: Annotated[dict[str, str | None], Field()] = Field(
        default_factory=dict,
    )
    channel: Annotated[str | None, Field()] = None
    channel_prefix: Annotated[str | None, Field()] = None
    chat: Annotated[str | None, Field()] = None
    # NOTE: None sees every topic of the chat; an empty key only what is outside them
    thread_key: Annotated[str | None, Field()] = None

    agents: frozenset[str] | None = None
    bound_channel: str | None = None
    bound_chat: str | None = None

    def select(self, value: ExecutorTarget) -> ExecutorTarget:
        target = executor_selection(value)
        model = target.model or self.executor_models.get(target.executor)
        return (
            target.executor
            if model is None
            else ExecutorSelection(executor=target.executor, model=model)
        )

    @property
    def unrestricted(self) -> bool:
        return (
            self.channel is None
            and self.channel_prefix is None
            and self.bound_channel is None
        )


ADMIN = RunScope(creator='cli', executors=None)


class RunSpec(AppValue):
    job: bool = False
    schedule_id: Annotated[UUID | None, Field(exclude=True)] = None
    # NOTE: a task named by the caller; a run inherits the task of whatever started it
    task_id: Annotated[UUID | None, Field(exclude=True)] = None
    kind: Annotated[str, Field()]
    executors: Annotated[ExecutorChoices, Field()]
    payload: Annotated[JsonValue, Field()]
    timeout_s: Annotated[int, Field()] = 1800
    claim_timeout_s: Annotated[int, Field()] = 45
    max_attempts: Annotated[int, Field()] = 2
    priority: Annotated[int, Field()] = 0
    not_before: Annotated[datetime | None, Field()] = None
    expires_after: Annotated[timedelta | None, Field()] = timedelta(days=1)
    idempotency_key: Annotated[str | None, Field()] = None
    origin: Annotated[tuple[str, str | None] | None, Field()] = None
    # NOTE: the topic of `origin`; an `origin_scope` names its own
    thread_key: Annotated[str, Field()] = ''
    origin_scope: Annotated[RunOrigin | None, Field()] = None
    notify: Annotated[RunNotify, Field()] = 'failure'
    session_mode: Annotated[SessionMode, Field()] = 'shared'
    inputs: Annotated[tuple[UUID, ...], Field()] = ()
    # NOTE: a delegated turn picks its sessions up at claim, from the workspace's last run
    resumes: Annotated[bool, Field()] = False
    # NOTE: goes on in the workspace and session of its task, when its creator owns the task
    continues: Annotated[bool, Field()] = False


class ScheduleSpec(AppValue):
    start: Annotated[datetime | None, Field()] = None
    rrule: Annotated[str, Field()]
    timezone: Annotated[str, Field()]
    prompt: Annotated[str, Field()]
    kind: Annotated[str, Field()] = 'turn'
    # NOTE: None schedules a native agent turn; an executor name schedules a runner run
    executor: Annotated[ExecutorTarget | None, Field()] = None
    origin_scope: Annotated[RunOrigin | None, Field()] = None
    timeout_s: Annotated[int, Field()] = 1800
    max_attempts: Annotated[int, Field()] = 2
    # NOTE: the task the schedule works for; it stops when the task closes
    task_id: Annotated[UUID | None, Field()] = None


class Schedule(AppEntity):
    id: Annotated[UUID, Field()]
    task_id: Annotated[UUID | None, Field()] = None
    creator: Annotated[str, Field()]
    channel: Annotated[str, Field()]
    chat: Annotated[str, Field()]
    rrule: Annotated[str, Field()]
    timezone: Annotated[str, Field()]
    status: Annotated[ScheduleStatus, Field()] = 'active'
    # NOTE: empty while the schedule is paused
    next_run: Annotated[datetime | None, Field()]
    executor: Annotated[ExecutorTarget | None, Field()] = None
    kind: Annotated[str, Field()]
    prompt: Annotated[str, Field()]
    origin_scope: Annotated[RunOrigin | None, Field()] = None
    timeout_s: Annotated[int, Field()]
    max_attempts: Annotated[int, Field()]
