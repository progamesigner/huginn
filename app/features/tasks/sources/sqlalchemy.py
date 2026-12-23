from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    column,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord, TimestampRecordMixin
from lib.database import Timestamp

_STATUSES = ('active', 'cancelled', 'done', 'expired', 'suggested')
_COMPLETIONS = ('auto', 'review')
_EVENTS = ('accepted', 'cancelled', 'done', 'expired', 'extended', 'reopened')
_ACTORS = ('agent', 'system', 'user')
_OPEN = text("status IN ('active', 'suggested')")


class TaskRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'task'
    __table_args__ = (
        ForeignKeyConstraint(['chat_id'], ['chat.id'], ondelete='CASCADE'),
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        UniqueConstraint('created_by', 'idempotency_key'),
        CheckConstraint(column('status').in_(_STATUSES), name='status_known'),
        CheckConstraint(
            column('completion').in_(_COMPLETIONS),
            name='completion_known',
        ),
        CheckConstraint(
            "(closed_at IS NOT NULL) = (status IN ('done', 'cancelled', 'expired'))",
            name='closed_is_final',
        ),
        # NOTE: hours, because a day's length depends on the time zone of the session
        CheckConstraint(
            "until_at > created_at AND until_at <= created_at + interval '4320 hours'",
            name='until_bounds',
        ),
        Index('ix_task_open_chat', 'chat_id', 'created_at', postgresql_where=_OPEN),
        Index('ix_task_open_until', 'until_at', postgresql_where=_OPEN),
    )

    chat_id: Mapped[UUID]
    # NOTE: the topic of the chat, not a conversation, because /new ends conversations
    thread_key: Mapped[Annotated[str, mapped_column(server_default=text("''"))]]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    title: Mapped[str]
    goal: Mapped[str]
    done_when: Mapped[str]
    status: Mapped[str]
    completion: Mapped[str]
    summary: Mapped[Annotated[str, mapped_column(server_default=text("''"))]]
    until_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    closed_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    created_by: Mapped[str]
    idempotency_key: Mapped[Annotated[str | None, mapped_column(default=None)]]


class TaskEventRecord(AppRecord):
    """A change to a task that no run or card of it already records."""

    __tablename__ = 'task_event'
    __table_args__ = (
        ForeignKeyConstraint(
            ['account_id'],
            ['identity_account.id'],
            ondelete='SET NULL',
        ),
        CheckConstraint(column('kind').in_(_EVENTS), name='kind_known'),
        CheckConstraint(column('actor').in_(_ACTORS), name='actor_known'),
        Index('ix_task_event_task_id', 'task_id', 'created_at'),
    )

    task_id: Mapped[
        Annotated[UUID, mapped_column(ForeignKey(TaskRecord.id, ondelete='CASCADE'))]
    ]
    kind: Mapped[str]
    actor: Mapped[str]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    detail: Mapped[
        Annotated[
            JsonValue,
            mapped_column(nullable=False, server_default=text("'{}'::jsonb")),
        ]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
