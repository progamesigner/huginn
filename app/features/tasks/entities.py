from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from app.core.schema import AppEntity, AppValue

DEFAULT_LIFE = timedelta(days=30)
MAX_LIFE = timedelta(days=180)
# NOTE: how long before its end a task starts to wait for the person
EXPIRING = timedelta(hours=48)

type TaskStatus = Literal['suggested', 'active', 'done', 'cancelled', 'expired']
type TaskEnding = Literal['done', 'cancelled', 'expired']
type TaskCompletion = Literal['auto', 'review']
type TaskEventKind = Literal[
    'accepted',
    'cancelled',
    'done',
    'expired',
    'extended',
    'reopened',
]
type TaskActor = Literal['agent', 'system', 'user']
# NOTE: what an active task is doing is read from its runs and cards, never stored
type TaskState = Literal[
    'suggested',
    'working',
    'needs_you',
    'review',
    'waiting',
    'done',
    'cancelled',
    'expired',
]
type WaitingReason = Literal[
    'question',
    'approval',
    'review',
    'suggestion',
    'expiring',
]

# NOTE: the parts of a card's text; together they fit one Telegram message
type Title = Annotated[str, Field(min_length=1, max_length=200)]
type Goal = Annotated[str, Field(min_length=1, max_length=1500)]
type DoneWhen = Annotated[str, Field(min_length=1, max_length=1000)]
type Summary = Annotated[str, Field(max_length=3000)]

DIGEST_TIME = r'^([01][0-9]|2[0-3]):[0-5][0-9]$'
type DigestTime = Annotated[str, Field(pattern=DIGEST_TIME)]


class Digest(AppValue):
    """When a person gets the daily list of what waits for them; no time is never."""

    at: DigestTime | None
    time_zone: str


class TaskDraft(AppValue):
    title: Title
    goal: Goal
    done_when: DoneWhen
    until_at: datetime | None = None
    completion: TaskCompletion = 'auto'


class TaskChanges(AppValue):
    """What to change; a field left out stays as it is."""

    title: Title | None = None
    goal: Goal | None = None
    done_when: DoneWhen | None = None
    summary: Summary | None = None
    until_at: datetime | None = None
    completion: TaskCompletion | None = None


class Task(AppEntity):
    id: UUID
    channel: str
    chat: str
    thread_key: str
    account_id: Annotated[UUID | None, Field(exclude=True)]
    agent: str
    title: str
    goal: str
    done_when: str
    status: TaskStatus
    state: TaskState
    completion: TaskCompletion
    summary: str
    until_at: datetime
    next_check_at: datetime | None
    closed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class TimelineEntry(AppEntity):
    at: datetime
    kind: str
    status: str
    text: str = ''


class TaskDetail(AppEntity):
    task: Task
    # NOTE: newest first
    timeline: tuple[TimelineEntry, ...]


class WaitingItem(AppEntity):
    """One thing only the person can move on: a card to answer, or a task to decide on."""

    reason: WaitingReason
    # NOTE: empty for a card marked sensitive, whose words stay on the card
    text: str
    expires_at: datetime
    agent: str | None
    task: Task | None = None
    interaction_id: UUID | None = None
