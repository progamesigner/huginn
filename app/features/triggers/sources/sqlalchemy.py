from datetime import datetime
from typing import Annotated
from uuid import UUID

from sqlalchemy import Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord


class TriggerDelivery(AppRecord):
    __tablename__ = 'trigger_deliveries'
    __table_args__ = (
        UniqueConstraint(
            'trigger_name',
            'delivery',
            name='uq_trigger_deliveries_name_delivery',
        ),
        Index('ix_trigger_deliveries_due', 'due'),
    )

    trigger_name: Mapped[str]
    delivery: Mapped[UUID]
    digest: Mapped[str]
    agent: Mapped[str]
    channel: Mapped[str]
    chat: Mapped[str]
    session_mode: Mapped[Annotated[str, mapped_column(server_default=text("'shared'"))]]
    prompt: Mapped[str]
    answer: Mapped[Annotated[str | None, mapped_column(default=None)]]
    due: Mapped[Annotated[datetime | None, mapped_column(default=None)]]
    failures: Mapped[Annotated[int, mapped_column(server_default=text('0'))]]
