from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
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

_EMPTY_JSON = text("'{}'::jsonb")
_SESSION_MODES = ('isolated', 'shared')
_WEBHOOK_STATUSES = ('active', 'disabled')


class TriggerWebhookRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'trigger_webhook'
    __table_args__ = (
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
        UniqueConstraint('secret_token_hash'),
        CheckConstraint(
            column('session_mode').in_(_SESSION_MODES),
            name='session_mode_known',
        ),
        CheckConstraint(
            column('status').in_(_WEBHOOK_STATUSES),
            name='status_known',
        ),
        CheckConstraint('rate_limit_per_min > 0', name='rate_limit_positive'),
        Index('ix_trigger_webhook_chat_id', 'chat_id'),
    )

    chat_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    name: Mapped[str]
    secret_token_hash: Mapped[bytes]
    session_mode: Mapped[Annotated[str, mapped_column(server_default=text("'shared'"))]]
    status: Mapped[Annotated[str, mapped_column(server_default=text("'active'"))]]
    rate_limit_per_min: Mapped[Annotated[int, mapped_column(server_default=text('30'))]]


class TriggerCallbackRecord(AppRecord):
    __tablename__ = 'trigger_callback'
    __table_args__ = (
        Index(
            'ix_trigger_callback_parent_run_id',
            'parent_run_id',
            postgresql_where=text('parent_run_id IS NOT NULL'),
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
        UniqueConstraint('token_hash'),
        CheckConstraint(
            'max_uses > 0 AND use_count >= 0 AND use_count <= max_uses',
            name='use_count_bounds',
        ),
        Index('ix_trigger_callback_chat_id', 'chat_id'),
        Index(
            'ix_trigger_callback_expires_at',
            'expires_at',
            postgresql_where=text('revoked_at IS NULL'),
        ),
    )

    chat_id: Mapped[UUID]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    parent_run_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    token_hash: Mapped[bytes]
    context: Mapped[
        Annotated[JsonValue, mapped_column(nullable=False, server_default=_EMPTY_JSON)]
    ]
    max_uses: Mapped[Annotated[int, mapped_column(server_default=text('1'))]]
    use_count: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
    expires_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    revoked_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]


class TriggerDecisionRecord(AppRecord):
    __tablename__ = 'trigger_decision'
    __table_args__ = (UniqueConstraint('trigger_name', 'idempotency_key'),)

    trigger_name: Mapped[str]
    idempotency_key: Mapped[str]
    correlation: Mapped[Annotated[JsonValue, mapped_column(nullable=False)]]
    choice: Mapped[str]
    confidence: Mapped[float | None]
    probabilities: Mapped[Annotated[JsonValue, mapped_column(nullable=False)]]
    model: Mapped[str]
    created_at: Mapped[datetime]
