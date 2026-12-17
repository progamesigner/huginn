from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from app.contracts.channels import (
    ActionButton,
    ContentBlock,
    MessageUrgency,
)
from app.core.schema import AppRequest, AppResponse


# NOTE: one shape for every way a file arrives; which fields are set says which way,
# and the service turns that into bytes or a refusal before any stream opens
class AttachmentInput(AppRequest):
    blob: Annotated[str | None, Field()] = None
    data: Annotated[str | None, Field()] = None
    mime: Annotated[str | None, Field()] = None
    name: Annotated[str | None, Field()] = None
    url: Annotated[str | None, Field()] = None


class UploadedBlob(AppResponse):
    id: Annotated[str, Field()]
    kind: Annotated[str, Field()]
    mime: Annotated[str, Field()]
    size: Annotated[int, Field()]
    name: Annotated[str | None, Field()] = None


class PushMessageRequest(AppRequest):
    channel: Annotated[str | None, Field(min_length=1)] = None
    chat: Annotated[str | None, Field(min_length=1)] = None
    text: Annotated[str, Field(min_length=1, max_length=8000)]
    agent: Annotated[str | None, Field(min_length=1)] = None
    context: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)
    urgency: Annotated[MessageUrgency, Field()] = 'normal'
    sensitive: Annotated[bool, Field()] = False
    blocks: Annotated[tuple[ContentBlock, ...], Field()] = ()
    actions: Annotated[tuple[ActionButton, ...], Field()] = ()


class PushedMessage(AppResponse):
    anchor_id: Annotated[UUID, Field()]
    channel: Annotated[str, Field()]
    chat: Annotated[str, Field()]
    external_message_id: str | None = None
    delivery_status: Literal['pending', 'sent', 'failed'] = 'sent'
    delivery_event_id: UUID | None = None


class EditMessageRequest(AppRequest):
    text: Annotated[str | None, Field(min_length=1, max_length=8000)] = None
    blocks: tuple[ContentBlock, ...] | None = None
    actions: tuple[ActionButton, ...] | None = None

    @model_validator(mode='after')
    def changes(self) -> Self:
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError('provide text, blocks, or actions; null is not a change')
        return self


class CancelInteractionRequest(AppRequest):
    label: Annotated[str | None, Field(min_length=1, max_length=200)] = None
