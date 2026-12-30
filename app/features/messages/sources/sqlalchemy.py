from datetime import datetime
from typing import Annotated

from pydantic import JsonValue
from sqlalchemy import CheckConstraint, Index, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord
from lib.database import Timestamp


class PushRecord(AppRecord):
    __tablename__ = 'message_push'
    __table_args__ = (
        Index('ix_message_push_key', 'api_key', 'idempotency_key', unique=True),
        Index('ix_message_push_updated_at', 'updated_at'),
        CheckConstraint("status IN ('pending', 'sent', 'failed')", name='status'),
        CheckConstraint("(status = 'sent') = (receipt IS NOT NULL)", name='receipt'),
    )

    api_key: Mapped[str]
    idempotency_key: Mapped[str]
    request_hash: Mapped[str]
    outbox_migration: Mapped[Annotated[str | None, mapped_column(default=None)]]
    status: Mapped[str]
    receipt: Mapped[
        Annotated[JsonValue | None, mapped_column(JSONB(none_as_null=True))]
    ]
    created_at: Mapped[
        Annotated[datetime, mapped_column(Timestamp(), server_default=func.now())]
    ]
    updated_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
