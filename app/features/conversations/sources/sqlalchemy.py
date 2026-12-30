from datetime import datetime
from typing import Annotated, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord, TimestampRecordMixin
from lib.database import DatabaseDeclarativeBase, Timestamp

_EMPTY_JSON = text("'{}'::jsonb")


class ConversationRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'chat'
    __table_args__ = (UniqueConstraint('channel', 'external_id'),)

    channel: Mapped[str]
    chat_id: Mapped[str] = cast('Mapped[str]', mapped_column('external_id'))
    paused_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    compact_version: Mapped[Annotated[int, mapped_column(server_default='0')]]
    summarized_through_turn_id: Mapped[
        Annotated[UUID | None, mapped_column(default=None)]
    ]
    reset_through_turn_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]


class EventConversationRecord(AppRecord):
    __tablename__ = 'conversation'
    __table_args__ = (
        UniqueConstraint('chat_id', 'id'),
        CheckConstraint('last_seq >= 0', name='last_seq_nonnegative'),
        Index(
            'uq_conversation_open',
            'chat_id',
            'thread_key',
            unique=True,
            postgresql_where=text('ended_at IS NULL'),
        ),
    )

    chat_id: Mapped[
        Annotated[UUID, mapped_column(ForeignKey('chat.id', ondelete='CASCADE'))]
    ]
    thread_key: Mapped[Annotated[str, mapped_column(server_default='')]]
    agent: Mapped[Annotated[str | None, mapped_column(default=None)]]
    group_agents: Mapped[
        Annotated[list[str] | None, mapped_column(ARRAY(Text), default=None)]
    ]
    last_seq: Mapped[Annotated[int, mapped_column(BigInteger, server_default='0')]]
    started_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    ended_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]


class HTTPGroupMemberRecord(AppRecord):
    __tablename__ = 'http_group_member'
    __table_args__ = (UniqueConstraint('conversation_id', 'member'),)

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(ForeignKey('conversation.id', ondelete='CASCADE')),
        ]
    ]
    member: Mapped[str]
    owner: Mapped[bool]


class EventRecord(AppRecord):
    __tablename__ = 'conversation_event'
    __table_args__ = (
        Index(
            'ix_conversation_event_trigger_schedule_id',
            'trigger_schedule_id',
            postgresql_where=text('trigger_schedule_id IS NOT NULL'),
        ),
        UniqueConstraint('conversation_id', 'seq'),
        UniqueConstraint(
            'conversation_id',
            'id',
            name='uq_conversation_event_reference',
        ),
        ForeignKeyConstraint(
            ['conversation_id', 'reply_to_id'],
            ['conversation_event.conversation_id', 'conversation_event.id'],
            name='fk_conversation_event_reply',
            ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['conversation_id', 'target_id'],
            ['conversation_event.conversation_id', 'conversation_event.id'],
            name='fk_conversation_event_target',
            ondelete='CASCADE',
        ),
        CheckConstraint(
            "kind IN ('message', 'tool_call', 'tool_result', 'card', 'answer', 'reaction', "
            "'revision', 'retraction', 'steer', 'trigger', 'run_result', 'notice', 'summary')",
            name='kind_known',
        ),
        CheckConstraint(
            "author IN ('user', 'agent', 'service', 'system')",
            name='author_known',
        ),
        CheckConstraint(
            "author != 'user' OR account_id IS NOT NULL OR actor_external_id IS NOT NULL OR legacy",
            name='user_identity',
        ),
        CheckConstraint(
            "author != 'agent' OR agent IS NOT NULL",
            name='agent_identity',
        ),
        CheckConstraint(
            "author != 'service' OR api_key IS NOT NULL",
            name='service_identity',
        ),
        CheckConstraint(
            "(account_id IS NULL OR author = 'user') AND (agent IS NULL OR author = 'agent') "
            "AND (api_key IS NULL OR author = 'service')",
            name='author_identity',
        ),
        CheckConstraint(
            "kind NOT IN ('reaction', 'revision', 'retraction') OR target_id IS NOT NULL",
            name='target_required',
        ),
        CheckConstraint('seq > 0', name='seq_positive'),
        CheckConstraint(
            'idempotency_key IS NULL OR api_key IS NOT NULL',
            name='idempotency_identity',
        ),
        Index(
            'uq_conversation_event_idempotency',
            'api_key',
            'idempotency_key',
            unique=True,
            postgresql_where=text('idempotency_key IS NOT NULL'),
        ),
        Index(
            'ix_conversation_event_interaction_id',
            'interaction_id',
            postgresql_where=text('interaction_id IS NOT NULL'),
        ),
        Index(
            'ix_conversation_event_agent_run_id',
            'agent_run_id',
            postgresql_where=text('agent_run_id IS NOT NULL'),
        ),
        Index(
            'ix_conversation_event_target_id',
            'target_id',
            postgresql_where=text('target_id IS NOT NULL'),
        ),
        Index(
            'ix_conversation_event_summary',
            'conversation_id',
            text('seq DESC'),
            postgresql_where=text("kind = 'summary'"),
        ),
        Index('ix_conversation_event_occurred_at', 'occurred_at', 'id'),
    )

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(ForeignKey('conversation.id', ondelete='CASCADE')),
        ]
    ]
    seq: Mapped[Annotated[int, mapped_column(BigInteger)]]
    kind: Mapped[str]
    author: Mapped[str]
    account_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey('identity_account.id', ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]
    actor_external_id: Mapped[Annotated[str | None, mapped_column(default=None)]]
    actor_name: Mapped[Annotated[str | None, mapped_column(default=None)]]
    agent: Mapped[Annotated[str | None, mapped_column(default=None)]]
    api_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    reply_to_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    target_id: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    agent_run_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey('agent_run.id', ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]
    interaction_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey('interaction.id', ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]
    trigger_schedule_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey('trigger_schedule.id', ondelete='SET NULL'),
                default=None,
            ),
        ]
    ]
    body: Mapped[Annotated[JsonValue, mapped_column(nullable=False)]]
    idempotency_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    idempotency_batch_size: Mapped[Annotated[int | None, mapped_column(default=None)]]
    legacy: Mapped[Annotated[bool, mapped_column(server_default=text('false'))]]
    occurred_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]


class EventBlobRecord(DatabaseDeclarativeBase):
    __tablename__ = 'conversation_event_blob'
    __table_args__ = (
        CheckConstraint('position >= 0', name='position_nonnegative'),
        Index('ix_conversation_event_blob_blob_id', 'blob_id'),
    )

    event_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey('conversation_event.id', ondelete='CASCADE'),
                primary_key=True,
            ),
        ]
    ]
    position: Mapped[Annotated[int, mapped_column(primary_key=True)]]
    blob_id: Mapped[
        Annotated[UUID, mapped_column(ForeignKey('blob.id', ondelete='CASCADE'))]
    ]


class EventMessageRecord(AppRecord):
    __tablename__ = 'conversation_event_message'
    __table_args__ = (
        UniqueConstraint('event_id', 'part'),
        Index(
            'uq_conversation_event_message_external',
            'channel',
            'external_chat_id',
            'external_message_id',
            unique=True,
            postgresql_where=text('external_message_id IS NOT NULL'),
        ),
        CheckConstraint("direction IN ('in', 'out')", name='direction_known'),
        CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed', 'received')",
            name='status_known',
        ),
        CheckConstraint('part >= 0', name='part_nonnegative'),
        CheckConstraint('attempts >= 0', name='attempts_nonnegative'),
        CheckConstraint('ambiguous_replays BETWEEN 0 AND 1', name='ambiguity_bounds'),
        CheckConstraint(
            "(status = 'sending') = (claim_token IS NOT NULL) "
            "AND (status != 'sending' OR next_attempt_at IS NOT NULL)",
            name='sending_lease',
        ),
        CheckConstraint(
            "direction != 'in' OR (status = 'received' AND external_message_id IS NOT NULL)",
            name='received_message',
        ),
        Index(
            'ix_conversation_event_message_due',
            'channel',
            'next_attempt_at',
            postgresql_where=text(
                "direction = 'out' AND status IN ('pending', 'sending')",
            ),
        ),
        Index('ix_conversation_event_message_chat', 'channel', 'external_chat_id'),
        Index(
            'ix_conversation_event_message_chat_active',
            'channel',
            'external_chat_id',
            'status',
            postgresql_where=text(
                "direction = 'out' AND status IN ('pending', 'sending')",
            ),
        ),
    )

    event_id: Mapped[
        Annotated[
            UUID,
            mapped_column(ForeignKey('conversation_event.id', ondelete='CASCADE')),
        ]
    ]
    part: Mapped[Annotated[int, mapped_column(SmallInteger)]]
    direction: Mapped[str]
    channel: Mapped[str]
    external_chat_id: Mapped[str]
    external_message_id: Mapped[Annotated[str | None, mapped_column(default=None)]]
    status: Mapped[str]
    claim_token: Mapped[Annotated[UUID | None, mapped_column(default=None)]]
    attempts: Mapped[Annotated[int, mapped_column(server_default='0')]]
    ambiguous_replays: Mapped[
        Annotated[int, mapped_column(SmallInteger, server_default='0')]
    ]
    delivery: Mapped[
        Annotated[JsonValue, mapped_column(nullable=False, server_default=_EMPTY_JSON)]
    ]
    last_error: Mapped[Annotated[str | None, mapped_column(default=None)]]
    next_attempt_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]
    sent_at: Mapped[Annotated[datetime | None, mapped_column(default=None)]]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]


class EventSessionRecord(AppRecord):
    __tablename__ = 'conversation_session'
    __table_args__ = (
        UniqueConstraint(
            'conversation_id',
            'agent',
            'executor',
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            'through_seq IS NULL OR through_seq >= 0',
            name='through_seq_nonnegative',
        ),
    )

    conversation_id: Mapped[
        Annotated[
            UUID,
            mapped_column(ForeignKey('conversation.id', ondelete='CASCADE')),
        ]
    ]
    agent: Mapped[str]
    executor: Mapped[Annotated[str | None, mapped_column(default=None)]]
    external_session_id: Mapped[Annotated[str | None, mapped_column(default=None)]]
    through_seq: Mapped[Annotated[int | None, mapped_column(BigInteger, default=None)]]


class EventStoreMetaRecord(AppRecord):
    __tablename__ = 'conversation_event_store_meta'
    __table_args__ = (CheckConstraint('singleton', name='singleton_true'),)

    singleton: Mapped[
        Annotated[bool, mapped_column(unique=True, server_default=text('true'))]
    ]
    dirty: Mapped[Annotated[bool, mapped_column(server_default=text('false'))]]
