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


class Job(AppEntity):
    id: Annotated[UUID, Field()]
    kind: Annotated[str, Field()]
    executors: Annotated[tuple[str, ...], Field()]
    payload: Annotated[JsonValue, Field()]
    priority: Annotated[int, Field()] = 0
    timeout_s: Annotated[int, Field()]
    status: Annotated[JobStatus, Field()]
    attempt: Annotated[int, Field()] = 0
    max_attempts: Annotated[int, Field()]
    not_before: Annotated[datetime, Field()]
    idempotency_key: Annotated[str | None, Field()] = None
    claimed_by: Annotated[str | None, Field()] = None
    lease_until: Annotated[datetime | None, Field()] = None
    origin_channel: Annotated[str | None, Field()] = None
    origin_chat: Annotated[str | None, Field()] = None
    result: Annotated[JsonValue, Field()] = None
    error: Annotated[str | None, Field()] = None
    created_at: Annotated[datetime | None, Field()] = None
    finished_at: Annotated[datetime | None, Field()] = None


class ClaimedJob(AppEntity):
    job: Annotated[Job, Field()]
    executor: Annotated[str, Field()]
    # NOTE: shown once; only its hash is stored, and a new attempt replaces it
    token: Annotated[str, Field()]
