from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from app.core.schema import AppEntity, AppValue

EVENT_KINDS = (
    'message',
    'tool_call',
    'tool_result',
    'card',
    'answer',
    'reaction',
    'revision',
    'retraction',
    'steer',
    'trigger',
    'run_result',
    'notice',
    'summary',
)
AUTHORS = ('user', 'agent', 'service', 'system')
TARGET_KINDS = ('reaction', 'revision', 'retraction')


class EventDraft(AppValue):
    kind: str = 'message'
    author: str
    account_id: UUID | None = None
    actor_external_id: str | None = None
    actor_name: str | None = None
    agent: str | None = None
    api_key: str | None = None
    reply_to_id: UUID | None = None
    target_id: UUID | None = None
    agent_run_id: UUID | None = None
    interaction_id: UUID | None = None
    trigger_schedule_id: UUID | None = None
    body: dict[str, JsonValue] = Field(default_factory=dict)
    idempotency_key: str | None = None
    occurred_at: datetime | None = None
    blob_ids: tuple[UUID, ...] = ()

    @model_validator(mode='after')
    def valid_event(self) -> Self:
        if self.kind not in EVENT_KINDS or self.author not in AUTHORS:
            raise ValueError('Unknown event kind or author')
        if (
            self.author == 'user'
            and self.account_id is None
            and self.actor_external_id is None
        ):
            raise ValueError('User events require an account or channel identity')
        if self.author == 'agent' and self.agent is None:
            raise ValueError('Agent events require an agent')
        if self.author == 'service' and self.api_key is None:
            raise ValueError('Service events require an API key name')
        if (
            (self.account_id is not None and self.author != 'user')
            or (self.agent is not None and self.author != 'agent')
            or (self.api_key is not None and self.author != 'service')
        ):
            raise ValueError('Author identities must match the author')
        if self.kind in TARGET_KINDS and self.target_id is None:
            raise ValueError('This event kind requires a target')
        if self.idempotency_key is not None and self.api_key is None:
            raise ValueError('Idempotency requires an API key name')
        if self.occurred_at is not None and self.occurred_at.tzinfo is None:
            raise ValueError('occurred_at requires a time zone')
        return self


class Event(AppEntity):
    id: UUID
    conversation_id: UUID
    seq: int
    kind: str
    author: str
    body: JsonValue
    occurred_at: datetime
    created_at: datetime
    account_id: UUID | None = None
    actor_external_id: str | None = None
    actor_name: str | None = None
    agent: str | None = None
    api_key: str | None = None
    reply_to_id: UUID | None = None
    target_id: UUID | None = None
    agent_run_id: UUID | None = None
    interaction_id: UUID | None = None
    trigger_schedule_id: UUID | None = None
    idempotency_key: str | None = None
    legacy: bool = False


class EventConversation(AppEntity):
    id: UUID
    chat_id: UUID
    thread_key: str
    agent: str | None
    last_seq: int
    started_at: datetime
    ended_at: datetime | None
