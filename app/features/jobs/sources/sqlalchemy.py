from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    column,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord, TimestampRecordMixin
from app.features.jobs.entities import ATTEMPT_STATUSES, JOB_NOTIFY, JOB_STATUSES
from lib.database import Timestamp

_SCHEDULE_MODES = ('cron', 'once')
_SCHEDULE_STATUSES = ('active', 'cancelled', 'completed', 'paused')
_RUN_RUNTIME_KINDS = ('api', 'runner')
_RUN_KINDS = ('background', 'subagent', 'turn')
_RUN_SESSION_MODES = ('isolated', 'shared')
_RUN_STATUSES = (
    'cancelled',
    'expired',
    'failed',
    'queued',
    'running',
    'succeeded',
    'waiting_for_input',
)
_RUN_ATTEMPT_STATUSES = (
    'cancelled',
    'failed',
    'lost',
    'running',
    'succeeded',
    'waiting_for_input',
)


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


class TriggerScheduleRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'trigger_schedule'
    __table_args__ = (
        ForeignKeyConstraint(
            ['conversation_id'],
            ['conversation.id'],
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        CheckConstraint(column('mode').in_(_SCHEDULE_MODES), name='mode_known'),
        CheckConstraint(column('status').in_(_SCHEDULE_STATUSES), name='status_known'),
        CheckConstraint(
            "(mode = 'cron' AND cron IS NOT NULL AND run_at_local IS NULL) OR "
            "(mode = 'once' AND run_at_local IS NOT NULL AND cron IS NULL)",
            name='mode_fields',
        ),
        CheckConstraint(
            'max_runs IS NULL OR run_count <= max_runs',
            name='run_count_bounds',
        ),
        Index('ix_trigger_schedule_conversation_id', 'conversation_id'),
        Index(
            'ix_trigger_schedule_next_run_at',
            'next_run_at',
            postgresql_where=text("status = 'active' AND next_run_at IS NOT NULL"),
        ),
    )

    conversation_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    mode: Mapped[Annotated[str, mapped_column(server_default=text("'cron'"))]]
    cron: Mapped[Annotated[str | None, mapped_column(default=None)]]
    run_at_local: Mapped[
        Annotated[
            datetime | None,
            mapped_column(DateTime(timezone=False), default=None),
        ]
    ]
    time_zone: Mapped[str]
    next_run_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    max_runs: Mapped[Annotated[int | None, mapped_column(default=None)]]
    run_count: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'active'"))]]
    prompt: Mapped[str]
    executor: Mapped[Annotated[str | None, mapped_column(default=None)]]
    timeout_s: Mapped[int]
    max_attempts: Mapped[int]


class AgentRunRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'agent_run'
    __table_args__ = (
        ForeignKeyConstraint(
            ['conversation_id'],
            ['conversation.id'],
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['parent_run_id'],
            ['agent_run.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['schedule_id'],
            ['trigger_schedule.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['webhook_id'],
            ['trigger_webhook.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['callback_id'],
            ['trigger_callback.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['interaction_id'],
            ['interaction.id'],
            ondelete='SET NULL',
        ),
        UniqueConstraint('created_by', 'idempotency_key'),
        CheckConstraint(
            column('runtime_kind').in_(_RUN_RUNTIME_KINDS),
            name='runtime_kind_known',
        ),
        CheckConstraint(column('kind').in_(_RUN_KINDS), name='kind_known'),
        CheckConstraint(
            column('session_mode').in_(_RUN_SESSION_MODES),
            name='session_mode_known',
        ),
        CheckConstraint(column('status').in_(_RUN_STATUSES), name='status_known'),
        CheckConstraint(
            column('notify_policy').in_(JOB_NOTIFY),
            name='notify_policy_known',
        ),
        CheckConstraint('depth >= 0 AND depth <= 5', name='depth_bounds'),
        CheckConstraint(
            'num_nonnulls(schedule_id, webhook_id, callback_id, interaction_id) <= 1',
            name='single_origin_source',
        ),
        Index(
            'ix_agent_run_queued',
            'priority',
            'not_before_at',
            'id',
            postgresql_where=text("status = 'queued'"),
        ),
        Index('ix_agent_run_conversation_created', 'conversation_id', 'created_at'),
        Index(
            'ix_agent_run_parent_run_id',
            'parent_run_id',
            postgresql_where=text('parent_run_id IS NOT NULL'),
        ),
    )

    conversation_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    runtime_kind: Mapped[str]
    kind: Mapped[str]
    session_mode: Mapped[Annotated[str, mapped_column(server_default=text("'shared'"))]]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'queued'"))]]
    priority: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    depth: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    workspace_key: Mapped[str]
    prompt: Mapped[str]
    payload: Mapped[
        Annotated[
            JsonValue,
            mapped_column(nullable=False, server_default=text("'{}'::jsonb")),
        ]
    ]
    notify_policy: Mapped[
        Annotated[str, mapped_column(server_default=text("'failure'"))]
    ]
    timeout_s: Mapped[int]
    attempt_count: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    max_attempts: Mapped[Annotated[int, mapped_column(server_default=text('1'))]]
    not_before_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    expires_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    idempotency_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    created_by: Mapped[str]
    parent_run_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    schedule_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    webhook_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    callback_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    interaction_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    output: Mapped[Annotated[JsonValue, mapped_column(nullable=True, default=None)]]
    error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    finished_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]


class AgentRunExecutorRecord(AppRecord):
    __tablename__ = 'agent_run_executor'
    __table_args__ = (
        UniqueConstraint('agent_run_id', 'position'),
        UniqueConstraint(
            'agent_run_id',
            'executor',
            name='uq_agent_run_executor_agent_run_id_executor',
        ),
        Index('ix_agent_run_executor_executor_run', 'executor', 'agent_run_id'),
    )

    agent_run_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(AgentRunRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    position: Mapped[int]
    executor: Mapped[str]


class AgentRunAttemptRecord(AppRecord):
    __tablename__ = 'agent_run_attempt'
    __table_args__ = (
        UniqueConstraint('agent_run_id', 'number'),
        UniqueConstraint('token_hash'),
        CheckConstraint(
            column('status').in_(_RUN_ATTEMPT_STATUSES),
            name='status_known',
        ),
        Index(
            'ix_agent_run_attempt_running_lease',
            'lease_until',
            postgresql_where=text("status = 'running'"),
        ),
    )

    agent_run_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(AgentRunRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    number: Mapped[int]
    runner: Mapped[str]
    executor: Mapped[str]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'running'"))]]
    token_hash: Mapped[bytes]
    lease_until: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    deadline_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    started_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    finished_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]


class AgentRunSteerRecord(AppRecord):
    __tablename__ = 'agent_run_steer'
    __table_args__ = (
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        Index(
            'ix_agent_run_steer_pending',
            'agent_run_id',
            'created_at',
            postgresql_where=text('consumed_at IS NULL'),
        ),
    )

    agent_run_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(AgentRunRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    text: Mapped[str]
    consumed_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
