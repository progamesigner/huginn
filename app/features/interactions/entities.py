from datetime import datetime
from typing import Annotated, ClassVar, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, model_validator

from app.contracts.channels import ActionButton, MessageUrgency
from app.contracts.notices import Notice
from app.contracts.runs import RunClaim
from app.core.schema import AppValue
from app.features.notices.providers import render_label, render_notice

# NOTE: model-authored cards have this stripped, so only the server's cards open with it
MARK = '\U0001f510'


class Choice(AppValue):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=False)

    label: Annotated[str, Field(min_length=1, max_length=200)]
    value: Annotated[str, Field(min_length=1, max_length=2000)]


class InteractionContent(AppValue):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=False)

    kind: Literal['options', 'ask_user']
    prompt: Annotated[str, Field(min_length=1, max_length=8000)]
    choices: Annotated[tuple[Choice, ...], Field(max_length=10)] = ()
    free_text: bool = True
    links: tuple[ActionButton, ...] = ()
    expires_in_s: Annotated[int, Field(ge=1, le=7 * 86400)] = 86400
    agent: str | None = None
    context: dict[str, JsonValue] = Field(default_factory=dict)
    urgency: MessageUrgency = 'normal'

    @model_validator(mode='after')
    def valid_options(self) -> Self:
        if not self.choices and (self.kind == 'options' or not self.free_text):
            raise ValueError('provide at least one choice, or ask_user with free_text')
        if any(link.kind != 'link' for link in self.links):
            raise ValueError('links must contain only link actions')
        return self


class InteractionSpec(InteractionContent):
    request: dict[str, JsonValue] | None = None
    request_fingerprint: str | None = None
    author_agent: str | None = None
    api_key: str | None = None
    idempotency_key: str | None = None
    sensitive: bool = False
    account: UUID | None = None
    agent_run_id: UUID | None = None
    agent_run_claim: RunClaim | None = None
    worker_attempt: int | None = None
    # NOTE: event cards without an agent continue through the default router.
    chat_turn: bool = False
    denied_tools: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()


# NOTE: the server renders these two in the person's own language on delivery
_VERDICT = (
    Choice(label=render_label('label.approve', 'en'), value='approve'),
    Choice(label=render_label('label.reject', 'en'), value='reject'),
)


class ActionProposal(AppValue):
    author_agent: str | None = None
    account: UUID
    prompt: Annotated[str, Field(min_length=1, max_length=8000)]
    payload: Annotated[dict[str, JsonValue], Field(min_length=1, repr=False)]
    expires_in_s: Annotated[int, Field(ge=1, le=7 * 86400)] = 86400
    agent_run_id: UUID | None = None
    agent_run_claim: RunClaim | None = None
    worker_attempt: int | None = None
    context: dict[str, JsonValue] = Field(default_factory=dict)
    urgency: MessageUrgency = 'normal'
    denied_tools: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()
    agent: str | None = None
    # NOTE: only the permission gate may spend the approval of such a card
    tool_call: bool = False

    kind: ClassVar[Literal['propose_action']] = 'propose_action'
    choices: ClassVar = _VERDICT
    free_text: ClassVar = False
    links: ClassVar[tuple[ActionButton, ...]] = ()
    chat_turn: ClassVar = False


class TaskReview(AppValue):
    """A card on which the person accepts a task, or confirms that it is done."""

    task: UUID
    notice: Notice
    expires_in_s: Annotated[int, Field(ge=1)]
    account: UUID | None = None
    # NOTE: the agent whose turn takes the answer up
    agent: str
    agent_run_id: UUID | None = None
    agent_run_claim: RunClaim | None = None
    denied_tools: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()

    kind: ClassVar[Literal['review']] = 'review'
    choices: ClassVar = _VERDICT
    free_text: ClassVar = False
    links: ClassVar[tuple[ActionButton, ...]] = ()
    chat_turn: ClassVar = False
    urgency: ClassVar[MessageUrgency] = 'normal'
    worker_attempt: ClassVar[int | None] = None
    context: ClassVar[dict[str, JsonValue]] = {}

    @property
    def author_agent(self) -> str:
        return self.agent

    @property
    def prompt(self) -> str:
        return render_notice(self.notice, 'en')


class InteractionResponse(AppValue):
    model_config = ConfigDict(strict=False)
    index: int | None = None
    value: str | None = None
    text: str | None = None
    via: Literal['button', 'number', 'text', 'api']


class ResponseInput(AppValue):
    model_config = ConfigDict(extra='forbid', strict=False)

    index: Annotated[int | None, Field(ge=0, le=9)] = None
    text: Annotated[str | None, Field(min_length=1, max_length=8000)] = None

    @model_validator(mode='after')
    def one_answer(self) -> Self:
        if (self.index is None) == (self.text is None):
            raise ValueError('provide exactly one of index or text')
        return self


class Interaction(AppValue):
    model_config = ConfigDict(strict=False)
    chat_id: Annotated[UUID | None, Field(exclude=True)] = None
    conversation_id: Annotated[UUID | None, Field(exclude=True)] = None
    thread_key: Annotated[str, Field(exclude=True)] = ''
    task_id: Annotated[UUID | None, Field(exclude=True)] = None
    id: UUID
    status: Literal['pending', 'resolved', 'consumed', 'expired', 'cancelled']
    kind: Literal['options', 'ask_user', 'propose_action', 'review']
    channel: str
    chat: str
    prompt: str
    choices: tuple[Choice, ...]
    free_text: bool
    links: tuple[ActionButton, ...]
    account_id: UUID | None
    agent: str | None
    agent_run_id: UUID | None
    chat_turn: bool = False
    # NOTE: the denials of the turn that asked; the turn answering it keeps them
    denied_tools: Annotated[tuple[str, ...], Field(exclude=True)] = ()
    participants: Annotated[tuple[str, ...], Field(exclude=True)] = ()
    anchor_id: UUID | None = None
    external_message_id: str | None = None
    delivery_status: Literal['pending', 'sent', 'failed'] = 'sent'
    response: InteractionResponse | None = None
    resolved_by_account_id: UUID | None = None
    expires_at: datetime
    resolved_at: datetime | None = None
    consumed_at: datetime | None = None

    @property
    def verdict(self) -> bool:
        """Whether the buttons are the server's own Approve and Reject."""
        return self.kind in ('propose_action', 'review')

    def answer_text(self) -> str:
        if self.response is None:
            return ''
        label = (
            self.choices[self.response.index].label
            if self.response.index is not None
            else self.response.text or ''
        )
        return f'[Answer to "{self.prompt}": {label}]'
