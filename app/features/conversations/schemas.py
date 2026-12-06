from datetime import datetime
from uuid import UUID

from app.core.schema import AppResponse


class ConversationItem(AppResponse):
    preview: str | None
    conversation: str
    agent: str
    last_message_at: datetime


class ConversationList(AppResponse):
    conversations: list[ConversationItem]
    next_cursor: UUID | None


class MessagePart(AppResponse):
    role: str
    kind: str
    text: str | None
    blob: str | None
    name: str | None
    mime: str | None


class ConversationTurn(AppResponse):
    id: UUID
    agent: str
    created_at: datetime
    parts: list[MessagePart]


class ConversationHistory(AppResponse):
    conversation: str
    turns: list[ConversationTurn]
    next_cursor: UUID | None
