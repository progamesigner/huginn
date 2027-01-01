from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    column,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord, TimestampRecordMixin
from app.features.runs.entities import RUN_NOTIFY
from lib.database import Timestamp

_SCHEDULE_STATUSES = ('active', 'cancelled', 'completed', 'paused')
_RUN_RUNTIME_KINDS = ('api', 'runner')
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
    'timed_out',
    'waiting_for_input',
)


class TriggerScheduleRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'trigger_schedule'
    __table_args__ = (
        CheckConstraint(
            'kind COLLATE "C" ~ \'^[a-z0-9._:-]{1,64}$\'',
            name='kind_format',
        ),
        CheckConstraint('max_attempts > 0', name='max_attempts_positive'),
        ForeignKeyConstraint(
            ['chat_id'],
            ['chat.id'],
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(['task_id'], ['task.id'], ondelete='CASCADE'),
        CheckConstraint(column('status').in_(_SCHEDULE_STATUSES), name='status_known'),
        CheckConstraint(
            'max_runs IS NULL OR run_count <= max_runs',
            name='run_count_bounds',
        ),
        Index('ix_trigger_schedule_chat_id', 'chat_id'),
        Index(
            'ix_trigger_schedule_task_id',
            'task_id',
            postgresql_where=text('task_id IS NOT NULL'),
        ),
        Index(
            'ix_trigger_schedule_next_run_at',
            'next_run_at',
            postgresql_where=text("status = 'active' AND next_run_at IS NOT NULL"),
        ),
    )

    chat_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    task_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    rrule: Mapped[str]
    dtstart_at: Mapped[
        Annotated[datetime, mapped_column(Timestamp(), server_default=func.now())]
    ]
    time_zone: Mapped[str]
    next_run_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    max_runs: Mapped[Annotated[int | None, mapped_column(default=None)]]
    run_count: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'active'"))]]
    kind: Mapped[Annotated[str, mapped_column(server_default=text("'turn'"))]]
    prompt: Mapped[str]
    executor: Mapped[Annotated[str | None, mapped_column(default=None)]]
    model: Mapped[Annotated[str | None, mapped_column(Text(), default=None)]]
    origin_scope: Mapped[
        Annotated[JsonValue, mapped_column(nullable=True, default=None)]
    ]
    timeout_s: Mapped[int]
    max_attempts: Mapped[int]


class AgentRunRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'agent_run'
    __table_args__ = (
        CheckConstraint('attempt_count >= 0', name='attempt_count_nonnegative'),
        CheckConstraint('max_attempts > 0', name='max_attempts_positive'),
        Index(
            'ix_agent_run_schedule_id',
            'schedule_id',
            postgresql_where=text('schedule_id IS NOT NULL'),
        ),
        ForeignKeyConstraint(
            ['chat_id', 'conversation_id'],
            ['conversation.chat_id', 'conversation.id'],
            name='fk_agent_run_conversation_binding',
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['chat_id'],
            ['chat.id'],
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
        ForeignKeyConstraint(['task_id'], ['task.id'], ondelete='SET NULL'),
        UniqueConstraint('created_by', 'idempotency_key'),
        CheckConstraint(
            column('runtime_kind').in_(_RUN_RUNTIME_KINDS),
            name='runtime_kind_known',
        ),
        CheckConstraint(
            'input_through_seq IS NULL OR input_through_seq >= 0',
            name='input_through_seq_nonnegative',
        ),
        CheckConstraint('length(btrim(kind)) > 0', name='kind_non_empty'),
        CheckConstraint(
            column('session_mode').in_(_RUN_SESSION_MODES),
            name='session_mode_known',
        ),
        CheckConstraint(column('status').in_(_RUN_STATUSES), name='status_known'),
        CheckConstraint(
            column('notify_policy').in_(RUN_NOTIFY),
            name='notify_policy_known',
        ),
        CheckConstraint('depth >= 0 AND depth <= 5', name='depth_bounds'),
        CheckConstraint('claim_timeout_s > 0', name='claim_timeout_positive'),
        # NOTE: a finished run has a final status, and a final status other than cancel is finished
        CheckConstraint(
            "finished_at IS NULL OR status IN ('succeeded', 'failed', 'cancelled')",
            name='finished_is_final',
        ),
        CheckConstraint(
            "status NOT IN ('succeeded', 'failed') OR finished_at IS NOT NULL",
            name='final_is_finished',
        ),
        CheckConstraint(
            'num_nonnulls(schedule_id, webhook_id, callback_id, interaction_id) <= 1',
            name='single_origin_source',
        ),
        Index(
            'ix_agent_run_topic_holder',
            'topic_key',
            unique=True,
            postgresql_where=text(
                "finished_at IS NULL AND status IN ('running', 'cancelled')",
            ),
        ),
        Index(
            'ix_agent_run_claim',
            'not_before_at',
            'id',
            postgresql_where=text("runtime_kind = 'api' AND finished_at IS NULL"),
        ),
        Index(
            'ix_agent_run_queued',
            'priority',
            'not_before_at',
            'id',
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            'ix_agent_run_runner_queued',
            text('priority DESC'),
            'created_at',
            'id',
            postgresql_where=text("runtime_kind = 'runner' AND status = 'queued'"),
        ),
        Index('ix_agent_run_conversation_created', 'chat_id', 'created_at'),
        Index(
            'ix_agent_run_parent_run_id',
            'parent_run_id',
            postgresql_where=text('parent_run_id IS NOT NULL'),
        ),
        Index(
            'ix_agent_run_task_id',
            'task_id',
            'created_at',
            postgresql_where=text('task_id IS NOT NULL'),
        ),
        Index(
            'ix_agent_run_api_open',
            'created_at',
            postgresql_where=text("runtime_kind = 'api' AND finished_at IS NULL"),
        ),
        Index(
            'ix_agent_run_turn_finished',
            'finished_at',
            postgresql_where=text(
                "runtime_kind = 'api' AND kind = 'turn' AND finished_at IS NOT NULL",
            ),
        ),
    )

    conversation_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey('conversation.id', ondelete='CASCADE'),
                default=None,
            ),
        ]
    ]
    input_through_seq: Mapped[
        Annotated[
            int | None,
            mapped_column(
                BigInteger,
                default=None,
                comment='NULL means no conversation input boundary has been recorded.',
            ),
        ]
    ]
    chat_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    # NOTE: the task the run works on, beside whatever started it
    task_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    runtime_kind: Mapped[str]
    kind: Mapped[str]
    session_mode: Mapped[Annotated[str, mapped_column(server_default=text("'shared'"))]]
    resumes: Mapped[Annotated[bool, mapped_column(server_default=text('false'))]]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'queued'"))]]
    priority: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    depth: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    topic_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    workspace_key: Mapped[str]
    prompt: Mapped[str]
    payload: Mapped[
        Annotated[
            JsonValue,
            mapped_column(nullable=False, server_default=text("'{}'::jsonb")),
        ]
    ]
    origin_scope: Mapped[
        Annotated[JsonValue, mapped_column(nullable=True, default=None)]
    ]
    notify_policy: Mapped[
        Annotated[str, mapped_column(server_default=text("'failure'"))]
    ]
    timeout_s: Mapped[int]
    # NOTE: how long each executor in order waits unclaimed before the next may claim
    claim_timeout_s: Mapped[Annotated[int, mapped_column(server_default=text('45'))]]
    attempt_count: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    # NOTE: a trigger adds 1 per claim, TurnRepository.claim a random step; write nowhere else
    claim: Mapped[Annotated[int, mapped_column(BigInteger, server_default=text('1'))]]
    max_attempts: Mapped[Annotated[int, mapped_column(server_default=text('1'))]]
    not_before_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    expires_at: Mapped[
        Annotated[
            datetime | None,
            mapped_column(
                Timestamp(),
                default=None,
                comment='NULL means there is no deadline for claiming the queued run.',
            ),
        ]
    ]
    idempotency_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    created_by: Mapped[str]
    parent_run_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                default=None,
                comment='NULL with a parent_claim means the parent was deleted.',
            ),
        ]
    ]
    # NOTE: the parent's claim, only when the run answers inside that turn
    parent_claim: Mapped[
        Annotated[
            int | None,
            mapped_column(
                BigInteger,
                default=None,
                comment='NULL means this run is not tied to a particular claim of its parent.',
            ),
        ]
    ]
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
    model: Mapped[Annotated[str | None, mapped_column(Text(), default=None)]]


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
    executor_position: Mapped[int]
    runner: Mapped[str]
    executor: Mapped[str]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'running'"))]]
    token_hash: Mapped[bytes]
    lease_until: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    deadline_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    reason: Mapped[Annotated[str | None, mapped_column(default=None)]]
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


class TurnInputRecord(AppRecord):
    __tablename__ = 'turn_input'
    __table_args__ = (
        ForeignKeyConstraint(['run_id'], ['agent_run.id'], ondelete='CASCADE'),
        ForeignKeyConstraint(
            ['event_id'],
            ['conversation_event.id'],
            ondelete='SET NULL',
        ),
        UniqueConstraint('channel', 'update_id'),
        Index('ix_turn_input_run_id', 'run_id'),
    )

    run_id: Mapped[UUID]
    channel: Mapped[str]
    update_id: Mapped[Annotated[int, mapped_column(BigInteger)]]
    message: Mapped[Annotated[JsonValue, mapped_column(nullable=True)]]
    event_id: Mapped[UUID | None]
