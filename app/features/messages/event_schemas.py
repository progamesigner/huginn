from operator import not_
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.contracts.channels import ActionButton, ContentBlock, MessageUrgency
from app.core.schema import AppResponse
from app.features.interactions.entities import Choice, InteractionContent
from lib.llm import Effort

from .conversation_schemas import EventView, TargetRequest
from .schemas import AttachmentInput, EditMessageRequest


class EventTarget(TargetRequest):
    conversation_id: UUID | None = None
    # NOTE: left out when empty, so idempotency keys from before this field still match
    thread_key: Annotated[str, Field(max_length=256, exclude_if=not_)] = ''


class CreateEvent(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    kind: Literal['message', 'card'] = 'message'
    target: EventTarget | None = None
    text: Annotated[str, Field(max_length=8000)] = ''
    respond: bool = False
    discuss: bool = Field(default=False, strict=True, exclude_if=not_)
    reply_all: bool = Field(default=False, strict=True, exclude_if=not_)
    participants: tuple[Annotated[str, Field(pattern=r'\S')], ...] = Field(
        default_factory=tuple,
        min_length=2,
        max_length=8,
        exclude_if=not_,
    )
    rounds: int = Field(
        default_factory=lambda: 1,
        strict=True,
        ge=1,
        le=4,
        exclude_if=lambda n: n == 1,
    )
    model: str | None = Field(default=None, pattern=r'^[^/\s]+/\S+$', exclude_if=not_)
    effort: Effort | None = Field(default=None, exclude_if=not_)
    agent: Annotated[str | None, Field(min_length=1)] = None
    context: dict[str, JsonValue] = Field(default_factory=dict)
    blocks: tuple[ContentBlock, ...] = ()
    actions: tuple[ActionButton, ...] = ()
    attachments: Annotated[tuple[AttachmentInput, ...], Field(max_length=10)] = ()
    urgency: MessageUrgency = 'normal'
    sensitive: bool = False
    max_completion_tokens: Annotated[int | None, Field(gt=0)] = None

    @model_validator(mode='after')
    def valid(self) -> Self:
        if self.discuss:
            if self.reply_all or not self.agent:
                raise ValueError(
                    'Discussion needs an explicit agent and excludes reply_all',
                )
            if self.participants and (
                self.participants[0] != self.agent
                or len(set(self.participants)) != len(self.participants)
            ):
                raise ValueError(
                    'Participants must be distinct and start with the agent',
                )
        elif self.participants or 'rounds' in self.model_fields_set:
            raise ValueError('participants and rounds require discuss: true')
        if (self.discuss or self.reply_all) and (
            not self.respond
            or not self.target
            or self.target.channel != 'http-group'
            or self.model is not None
            or self.effort is not None
            or self.max_completion_tokens is not None
        ):
            raise ValueError(
                'Multiple replies require a group and respond without overrides',
            )
        if not self.respond and (self.model is not None or self.effort is not None):
            raise ValueError('model and effort require respond: true')
        if not self.text and not self.attachments:
            raise ValueError('An event requires content')
        if self.kind == 'card' and (
            self.respond
            or self.attachments
            or not any(action.kind == 'decision' for action in self.actions)
        ):
            raise ValueError(
                'Cards require decision actions and cannot respond or carry attachments',
            )
        if self.kind == 'message' and any(
            action.kind == 'decision' for action in self.actions
        ):
            raise ValueError('Decision actions require kind=card')
        if self.kind == 'card':
            InteractionContent(
                kind='options',
                prompt=self.text,
                free_text=False,
                choices=tuple(
                    Choice(label=action.label, value=action.value)
                    for action in self.actions
                    if action.kind == 'decision'
                ),
            )
        return self


class Revision(EditMessageRequest):
    model_config = ConfigDict(extra='forbid', frozen=True)

    @model_validator(mode='after')
    def valid_choices(self) -> Self:
        choices = tuple(
            Choice(label=action.label, value=action.value)
            for action in self.actions or ()
            if action.kind == 'decision'
        )
        if choices:
            InteractionContent(
                kind='options',
                prompt=self.text or 'revision',
                choices=choices,
                free_text=False,
            )
        return self


class Reaction(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    emoji: Annotated[str, Field(min_length=1, max_length=32)]


class RunLink(AppResponse):
    id: UUID
    url: str


class DeliveryReceipt(AppResponse):
    anchor_id: UUID
    delivery_event_id: UUID
    delivery_status: Literal['pending', 'sent', 'failed']
    external_message_id: str | None = None
    operation: Literal[
        'message',
        'revision',
        'retraction',
        'reaction',
        'cancellation',
    ] = 'message'
    status: str | None = None
    detail: str | None = None
    interaction_id: UUID | None = None


class EventReceipt(AppResponse):
    version: Literal[1] = 1
    event: EventView
    receipt: DeliveryReceipt | None = None
    run: RunLink | None = None
