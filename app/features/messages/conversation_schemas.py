from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)

from app.contracts.channels import CommandPrivacyContract
from app.core.schema import AppResponse, UTCTimestamp
from app.core.targets import TargetRequest
from app.features.conversations.providers import Event
from app.features.notices.providers import public_notice_body

__all__ = (
    'ConversationView',
    'CreateConversationRequest',
    'EventView',
    'GroupAgentsRequest',
    'GroupAgentsView',
    'MembershipRequest',
    'TargetRequest',
    'event_view',
)


def _distinct(names: list[str]) -> list[str]:
    if len(names) != len(set(names)):
        raise ValueError('Group agents must be distinct')
    return names


type GroupAgents = Annotated[
    list[Annotated[str, Field(pattern=r'\S')]],
    Field(min_length=1, json_schema_extra={'uniqueItems': True}),
    AfterValidator(_distinct),
]


class GroupAgentsRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    agents: GroupAgents


class GroupAgentsView(AppResponse):
    agents: list[str]


class CreateConversationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    agents: GroupAgents | None = None
    group: bool = Field(default=False, strict=True)
    target: TargetRequest | None = None
    thread_key: Annotated[str, Field(max_length=256)] = ''

    @model_validator(mode='after')
    def group_only(self) -> Self:
        if not self.group and self.agents is not None:
            raise ValueError('Only groups accept agents')
        return self


class MembershipRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    user: Annotated[
        str,
        Field(min_length=1, max_length=256, pattern=r'^[^\x00-\x1f\x7f]+$'),
    ]
    present: bool


class ConversationView(AppResponse):
    id: UUID
    target: TargetRequest
    thread_key: str
    agent: str | None
    started_at: UTCTimestamp
    ended_at: UTCTimestamp | None
    last_seq: int
    preview: str | None = None


class EventView(AppResponse):
    id: UUID
    conversation_id: UUID
    seq: int
    kind: str
    author: str
    author_name: str | None
    occurred_at: UTCTimestamp
    created_at: UTCTimestamp
    target_id: UUID | None
    reply_to_id: UUID | None
    run_id: UUID | None
    interaction_id: UUID | None
    content: dict[str, JsonValue]
    attachments: list[UUID] = Field(default_factory=list)


_CONTENT_FIELDS = {
    'message': ('text', 'media_kind', 'name', 'mime', 'complete'),
    'card': ('text',),
    'answer': ('text',),
    'reaction': ('emoji',),
    'revision': ('text', 'actions_only'),
    'retraction': (),
    'steer': ('text',),
    'trigger': ('text',),
    'run_result': ('text', 'status'),
    'notice': (),
    'summary': ('text', 'through_seq'),
    'tool_call': (),
    'tool_result': (),
}


# New kinds and notice parameters stay private until explicitly allowed here.
def event_view(
    event: Event,
    blobs: list[UUID] | None = None,
    *,
    privacy: CommandPrivacyContract | None = None,
) -> EventView:
    body = event.body if isinstance(event.body, dict) else {}
    content = dict[str, JsonValue]()
    command = (
        event.author == 'user'
        and event.kind == 'message'
        and any(
            isinstance(text, str)
            and text.lstrip().startswith('/')
            and (privacy is None or privacy.sensitive_input(text))
            for text in (body.get('text'), body.get('display_text'))
        )
    )
    sensitive = body.get('sensitive') is True or command
    if sensitive:
        content['sensitive'] = True
    elif event.kind == 'notice':
        content = public_notice_body(body)
    else:
        content = {
            key: body[key] for key in _CONTENT_FIELDS.get(event.kind, ()) if key in body
        }
        answering = body.get('answering')
        if event.kind == 'message' and isinstance(answering, dict):
            content['answering'] = {
                name: value
                for name in ('provider', 'model', 'executor', 'effort')
                if name != 'effort' or name in answering
                if isinstance(value := answering.get(name), str) or value is None
            }
        if 'text' in _CONTENT_FIELDS.get(event.kind, ()) and isinstance(
            body.get('display_text'),
            str,
        ):
            content['text'] = body['display_text']
    return EventView(
        id=event.id,
        conversation_id=event.conversation_id,
        seq=event.seq,
        kind=event.kind,
        author=event.author,
        author_name=event.actor_name
        if event.author == 'user'
        else event.agent
        if event.author == 'agent'
        else event.api_key
        if event.author == 'service'
        else None,
        occurred_at=event.occurred_at,
        created_at=event.created_at,
        target_id=event.target_id,
        reply_to_id=event.reply_to_id,
        run_id=event.agent_run_id,
        interaction_id=event.interaction_id,
        content=content,
        attachments=[] if sensitive else blobs or [],
    )
