from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.core.schema import AppEntity

type JobStatus = Literal['queued', 'running', 'succeeded', 'failed', 'cancelled']
JOB_STATUSES = (
    'queued',
    'running',
    'succeeded',
    'failed',
    'cancelled',
)

type AttemptStatus = Literal['running', 'succeeded', 'failed', 'lost', 'timed_out']
ATTEMPT_STATUSES = (
    'running',
    'succeeded',
    'failed',
    'lost',
    'timed_out',
)


class Job(AppEntity):
    id: Annotated[UUID, Field()]
    kind: Annotated[str, Field()]
    executors: Annotated[tuple[str, ...], Field()]
    payload: Annotated[JsonValue, Field()]
    priority: Annotated[int, Field()] = 0
    timeout_s: Annotated[int, Field()]
    # NOTE: a cancelled job keeps its running attempt until the runner reports
    status: Annotated[JobStatus, Field()]
    attempt: Annotated[int, Field()] = 0
    max_attempts: Annotated[int, Field()]
    not_before: Annotated[datetime, Field()]
    expires_at: Annotated[datetime | None, Field()] = None
    idempotency_key: Annotated[str | None, Field()] = None
    origin_channel: Annotated[str | None, Field()] = None
    origin_chat: Annotated[str | None, Field()] = None
    result: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field()] = None
    created_at: Annotated[datetime | None, Field()] = None
    finished_at: Annotated[datetime | None, Field()] = None


class Attempt(AppEntity):
    id: Annotated[UUID, Field()]
    job_id: Annotated[UUID, Field()]
    number: Annotated[int, Field()]
    runner: Annotated[str, Field()]
    executor: Annotated[str, Field()]
    status: Annotated[AttemptStatus, Field()]
    lease_until: Annotated[datetime, Field()]
    deadline: Annotated[datetime, Field()]
    error: Annotated[str | None, Field()] = None
    started_at: Annotated[datetime | None, Field()] = None
    finished_at: Annotated[datetime | None, Field()] = None


class ClaimedAttempt(AppEntity):
    attempt: Annotated[Attempt, Field()]
    job: Annotated[Job, Field()]
    # NOTE: shown once; only its hash is stored, and it dies with the attempt
    token: Annotated[str, Field()]


class Lease(AppEntity):
    lease_until: Annotated[datetime, Field()]
    cancelled: Annotated[bool, Field()]


class Outcome(AppEntity):
    attempt: Annotated[AttemptStatus, Field()]
    job: Annotated[JobStatus, Field()]
