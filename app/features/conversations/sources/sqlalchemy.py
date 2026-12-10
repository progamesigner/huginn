from datetime import datetime
from typing import Annotated, cast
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.records import AppRecord, TimestampRecordMixin
from lib.database import Timestamp

_EMPTY_JSON = text("'{}'::jsonb")


class ConversationRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'conversation'
    __table_args__ = (
        UniqueConstraint('channel', 'chat_id'),
        # NOTE: conversation_turn is declared below and points back here
        ForeignKeyConstraint(
            ['summarized_through_turn_id'],
            ['conversation_turn.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['reset_through_turn_id'],
            ['conversation_turn.id'],
            ondelete='SET NULL',
        ),
    )

    channel: Mapped[str]
    chat_id: Mapped[str]
    paused_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    compact_version: Mapped[Annotated[int, mapped_column(server_default='0')]]
    summarized_through_turn_id: Mapped[
        Annotated[UUID | None, mapped_column(default=None)]
    ]
    reset_through_turn_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]


class TurnRecord(AppRecord):
    __tablename__ = 'conversation_turn'
    __table_args__ = (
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
        Index('ix_conversation_turn_conversation_id', 'conversation_id', 'id'),
        Index(
            'ix_conversation_turn_account_id',
            'account_id',
            postgresql_where=text('account_id IS NOT NULL'),
        ),
        Index(
            'ix_conversation_turn_agent_run_id',
            'agent_run_id',
            postgresql_where=text('agent_run_id IS NOT NULL'),
        ),
    )

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(ConversationRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    account_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent_run_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent: Mapped[str]
    usage: Mapped[
        Annotated[JsonValue, mapped_column(nullable=False, server_default=_EMPTY_JSON)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    # NOTE: relationship() is typed Any, so the cast names the collection it maps
    parts = cast(
        'Mapped[list[PartRecord]]',
        relationship(
            'PartRecord',
            order_by=lambda: PartRecord.seq,
            cascade='all, delete-orphan',
        ),
    )


_ROLES = ('assistant', 'system', 'tool', 'user')
_KINDS = (
    'audio',
    'block',
    'document',
    'image',
    'summary',
    'text',
    'tool_call',
    'tool_result',
    'video',
)


class PartRecord(AppRecord):
    __tablename__ = 'conversation_part'
    __table_args__ = (
        ForeignKeyConstraint(
            ['blob_id'],
            ['blob.id'],
            ondelete='SET NULL',
        ),
        UniqueConstraint('turn_id', 'seq'),
        CheckConstraint(column('role').in_(_ROLES), name='role_known'),
        CheckConstraint(column('kind').in_(_KINDS), name='kind_known'),
        Index(
            'ix_conversation_part_blob_id',
            'blob_id',
            postgresql_where=text('blob_id IS NOT NULL'),
        ),
    )

    turn_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(TurnRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    seq: Mapped[int]
    role: Mapped[str]
    kind: Mapped[str]
    blob_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    payload: Mapped[Annotated[JsonValue, mapped_column(nullable=False)]]


class ConversationSessionRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'conversation_session'
    __table_args__ = (
        UniqueConstraint('conversation_id', 'agent'),
        Index('ix_conversation_session_conversation_id', 'conversation_id'),
    )

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(ConversationRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    agent: Mapped[str]
    executor: Mapped[Annotated[str | None, mapped_column(default=None)]]
    external_session_id: Mapped[Annotated[str | None, mapped_column(default=None)]]
    last_seen_turn_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey(TurnRecord.id, ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]


_ANCHOR_KINDS = (
    'external_push',
    'interaction',
    'run_notify',
    'run_progress',
    'run_result',
    'schedule_report',
    'trigger_alert',
    'turn_reply',
)


class ConversationAnchorRecord(AppRecord):
    __tablename__ = 'conversation_anchor'
    __table_args__ = (
        ForeignKeyConstraint(
            ['agent_run_id'],
            ['agent_run.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['schedule_id'],
            ['trigger_schedule.id'],
            ondelete='SET NULL',
        ),
        ForeignKeyConstraint(
            ['interaction_id'],
            ['interaction.id'],
            ondelete='SET NULL',
        ),
        UniqueConstraint('conversation_id', 'external_message_id'),
        CheckConstraint(column('kind').in_(_ANCHOR_KINDS), name='kind_known'),
        CheckConstraint(
            'num_nonnulls(turn_id, agent_run_id, schedule_id, interaction_id) <= 1',
            name='single_anchor_target',
        ),
        Index(
            'ix_conversation_anchor_turn_id',
            'turn_id',
            postgresql_where=text('turn_id IS NOT NULL'),
        ),
        Index(
            'ix_conversation_anchor_interaction_id',
            'interaction_id',
            postgresql_where=text('interaction_id IS NOT NULL'),
        ),
    )

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(ConversationRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    external_message_id: Mapped[str]
    kind: Mapped[str]
    agent: Mapped[Annotated[str | None, mapped_column(default=None)]]
    turn_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey(TurnRecord.id, ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]
    agent_run_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    schedule_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    interaction_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    context: Mapped[
        Annotated[JsonValue, mapped_column(nullable=False, server_default=_EMPTY_JSON)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    expires_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
