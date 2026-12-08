from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    column,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord
from app.features.jobs.entities import ATTEMPT_STATUSES, JOB_NOTIFY, JOB_STATUSES


class JobRecord(AppRecord):
    __tablename__ = 'jobs'
    __table_args__ = (
        CheckConstraint(column('status').in_(JOB_STATUSES), name='status_known'),
        CheckConstraint(column('notify').in_(JOB_NOTIFY), name='notify_known'),
        Index('ix_jobs_status_not_before', 'status', 'not_before'),
        Index('ix_jobs_origin', 'origin_channel', 'origin_chat'),
        # NOTE: each creator names its own retries; one caller's key never finds another's
        UniqueConstraint('created_by', 'idempotency_key'),
    )

    kind: Mapped[str]
    executors: Mapped[Annotated[list[str], mapped_column(ARRAY(Text()))]]
    payload: Mapped[
        Annotated[
            JsonValue,
            mapped_column(nullable=False, server_default=text("'{}'::jsonb")),
        ]
    ]
    priority: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    timeout_s: Mapped[int]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'queued'"))]]
    attempt: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    max_attempts: Mapped[int]
    not_before: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    expires_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]
    idempotency_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    created_by: Mapped[str]
    origin_channel: Mapped[Annotated[str | None, mapped_column(default=None)]]
    origin_chat: Mapped[Annotated[str | None, mapped_column(default=None)]]
    origin_scope: Mapped[
        Annotated[JsonValue, mapped_column(nullable=True, default=None)]
    ]
    notify: Mapped[Annotated[str, mapped_column(server_default=text("'failure'"))]]
    output: Mapped[Annotated[JsonValue, mapped_column(nullable=True, default=None)]]
    error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    updated_at: Mapped[
        Annotated[
            datetime,
            mapped_column(server_default=func.now(), onupdate=func.now()),
        ]
    ]
    finished_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]


class AttemptRecord(AppRecord):
    __tablename__ = 'job_attempts'
    __table_args__ = (
        CheckConstraint(column('status').in_(ATTEMPT_STATUSES), name='status_known'),
        Index('ix_job_attempts_status_lease_until', 'status', 'lease_until'),
    )

    job_id: Mapped[
        Annotated[
            UUID,
            mapped_column(ForeignKey(JobRecord.id, ondelete='CASCADE'), index=True),
        ]
    ]
    number: Mapped[int]
    runner: Mapped[str]
    executor: Mapped[str]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'running'"))]]
    token_hash: Mapped[Annotated[str | None, mapped_column(unique=True)]]
    lease_until: Mapped[datetime]
    deadline: Mapped[datetime]
    error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    started_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    finished_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]


class ScheduleRecord(AppRecord):
    __tablename__ = 'job_schedules'
    __table_args__ = (Index('ix_job_schedules_origin', 'channel', 'chat'),)

    creator: Mapped[str]
    channel: Mapped[str]
    chat: Mapped[str]
    cron: Mapped[str]
    timezone: Mapped[str]
    next_run: Mapped[Annotated[datetime, mapped_column(index=True)]]
    executor: Mapped[Annotated[str | None, mapped_column(default=None)]]
    kind: Mapped[str]
    prompt: Mapped[str]
    origin_scope: Mapped[
        Annotated[JsonValue, mapped_column(nullable=True, default=None)]
    ]
    timeout_s: Mapped[int]
    max_attempts: Mapped[int]
