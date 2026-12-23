from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.core.schema import AppEntity, AppValue

# NOTE: turns recorded for pushed messages and card answers, never a configured agent
PUSHED_AGENT = 'push'


class Conversation(AppEntity):
    summary_seq: int | None = None
    ended_at: datetime | None = None
    event_conversation_id: UUID | None = None
    cutoff_seq: int | None = None
    last_seq: int = 0
    id: Annotated[UUID, Field()]
    channel: Annotated[str, Field()]
    chat_id: Annotated[str, Field()]
    thread_key: Annotated[str, Field()] = ''
    created_at: Annotated[datetime | None, Field()] = None
    updated_at: Annotated[datetime | None, Field()] = None
    compact_version: Annotated[int, Field()] = 0
    summarized_through_turn_id: Annotated[UUID | None, Field()] = None
    reset_through_turn_id: Annotated[UUID | None, Field()] = None


class Part(AppValue):
    role: Annotated[str, Field()]
    kind: Annotated[str, Field()]
    payload: Annotated[Mapping[str, JsonValue], Field()] = Field(default_factory=dict)


class Turn(AppEntity):
    seq: int = 0
    boundary: bool = True
    id: Annotated[UUID, Field()]
    agent: Annotated[str, Field()]
    parts: Annotated[tuple[Part, ...], Field()] = ()
    usage: Annotated[Mapping[str, JsonValue], Field()] = Field(default_factory=dict)
    created_at: Annotated[datetime | None, Field()] = None


class ConversationAnchor(AppEntity):
    event_id: UUID | None = None
    id: Annotated[UUID, Field()]
    kind: Annotated[str, Field()]
    agent: Annotated[str | None, Field()] = None
    context: Annotated[Mapping[str, JsonValue], Field()] = Field(default_factory=dict)


class InteractionAnchor(AppValue):
    delivery_status: Literal['pending', 'sent', 'failed'] = 'sent'
    event_id: UUID | None = None
    id: UUID
    interaction_id: UUID
    conversation_id: UUID
    channel: str
    chat: str
    external_message_id: str
    agent: str | None = None
