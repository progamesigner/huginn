from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import UUID as SQLUUID
from sqlalchemy import CheckConstraint, Index
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord
from lib.database import Timestamp


class PushRecord(AppRecord):
    __tablename__ = 'message_push'
    __table_args__ = (
        Index('ix_message_push_key', 'api_key', 'idempotency_key', unique=True),
        Index('ix_message_push_updated_at', 'updated_at'),
        CheckConstraint("status IN ('pending', 'sent')", name='status'),
        CheckConstraint("(status = 'sent') = (receipt IS NOT NULL)", name='receipt'),
    )

    api_key: Mapped[str]
    idempotency_key: Mapped[str]
    request_hash: Mapped[str]
    status: Mapped[str]
    receipt: Mapped[
        Annotated[JsonValue | None, mapped_column(JSONB(none_as_null=True))]
    ]
    updated_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]


class OwnedMessageRecord(AppRecord):
    __tablename__ = 'message_owner'
    __table_args__ = (
        Index('ix_message_owner_interaction', 'interaction_id', unique=True),
        Index('ix_message_owner_api_key', 'api_key'),
        Index('ix_message_owner_created_at', 'created_at'),
    )

    created_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    api_key: Mapped[str]
    channel: Mapped[str]
    chat: Mapped[str]
    external_message_id: Mapped[str]
    interaction_id: Mapped[UUID | None]
    interaction_ids: Mapped[
        Annotated[list[UUID], mapped_column(ARRAY(SQLUUID(as_uuid=True)))]
    ]
    content: Mapped[Annotated[JsonValue, mapped_column(JSONB(), nullable=False)]]
    deleted: Mapped[bool]
    closed_label: Mapped[str | None]
