from typing import Annotated

from sqlalchemy import ARRAY, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord


class TelegramRoomRecord(AppRecord):
    __tablename__ = 'telegram_room'
    __table_args__ = (UniqueConstraint('chat'),)

    chat: Mapped[str]
    primary_channel: Mapped[str | None]
    active: Mapped[Annotated[list[str], mapped_column(ARRAY(Text))]]
    verified: Mapped[Annotated[dict[str, dict[str, int]], mapped_column(JSONB)]]
    joined_at_event: Mapped[Annotated[dict[str, int], mapped_column(JSONB)]]
    last_event: Mapped[Annotated[dict[str, int], mapped_column(JSONB)]]
