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

_INTERACTION_KINDS = ('ask_user', 'options', 'propose_action', 'review')
_INTERACTION_STATUSES = ('cancelled', 'consumed', 'expired', 'pending', 'resolved')
_EMPTY_JSON = text("'{}'::jsonb")


class InteractionRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'interaction'
    __table_args__ = (
        ForeignKeyConstraint(
            ['chat_id', 'conversation_id'],
            ['conversation.chat_id', 'conversation.id'],
            name='fk_interaction_conversation_binding',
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
            ['agent_run_id'],
            ['agent_run.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['resolved_by_account_id'],
            ['identity_account.id'],
            ondelete='RESTRICT',
        ),
        ForeignKeyConstraint(['task_id'], ['task.id'], ondelete='CASCADE'),
        CheckConstraint(column('kind').in_(_INTERACTION_KINDS), name='kind_known'),
        CheckConstraint(
            "kind != 'review' OR task_id IS NOT NULL",
            name='review_requires_task',
        ),
        CheckConstraint(
            column('status').in_(_INTERACTION_STATUSES),
            name='status_known',
        ),
        CheckConstraint(
            "kind != 'propose_action' OR payload_digest IS NOT NULL",
            name='propose_requires_digest',
        ),
        Index(
            'ix_interaction_pending_conversation',
            'chat_id',
            'created_at',
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            'ix_interaction_agent_run_id',
            'agent_run_id',
            postgresql_where=text('agent_run_id IS NOT NULL'),
        ),
        Index(
            'ix_interaction_task_id',
            'task_id',
            postgresql_where=text('task_id IS NOT NULL'),
        ),
        Index(
            'uq_interaction_pending_review',
            'task_id',
            unique=True,
            postgresql_where=text("kind = 'review' AND status = 'pending'"),
        ),
        Index(
            'ix_interaction_pending_expires_at',
            'expires_at',
            postgresql_where=text("status = 'pending'"),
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
    chat_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent_run_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    task_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    kind: Mapped[str]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'pending'"))]]
    prompt: Mapped[str]
    options: Mapped[
        Annotated[JsonValue, mapped_column(nullable=False, server_default=_EMPTY_JSON)]
    ]
    action_payload: Mapped[
        Annotated[JsonValue, mapped_column(nullable=True, default=None)]
    ]
    payload_digest: Mapped[Annotated[bytes | None, mapped_column(default=None)]]
    response: Mapped[Annotated[JsonValue, mapped_column(nullable=True, default=None)]]
    resolved_by_account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    expires_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    resolved_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    consumed_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]


class InteractionApprovalRecord(AppRecord):
    __tablename__ = 'interaction_approval'
    __table_args__ = (
        ForeignKeyConstraint(
            ['approver_account_id'],
            ['identity_account.id'],
            ondelete='RESTRICT',
        ),
        UniqueConstraint('token_hash'),
        Index('ix_interaction_approval_interaction_id', 'interaction_id'),
        Index('ix_interaction_approval_approver_account_id', 'approver_account_id'),
    )

    interaction_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(InteractionRecord.id, ondelete='RESTRICT'),
            ),
        ]
    ]
    approver_account_id: Mapped[UUID]
    payload_digest: Mapped[bytes]
    token_hash: Mapped[bytes]
    expires_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    consumed_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
