from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from operator import not_
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.notices import Notice

DECISION_DONE = 'huginn:chosen'

type AttachmentKind = Literal['audio', 'document', 'image']
type ArtifactKind = Literal['audio', 'document', 'image', 'video']
ATTACHMENT_LIMITS = MappingProxyType(
    {
        'image': 5 * 1024 * 1024,
        'audio': 10 * 1024 * 1024,
        'document': 20 * 1024 * 1024,
    },
)
type ToolPhase = Literal['started', 'finished', 'failed']
type TurnEnding = Literal['complete', 'timeout', 'exhausted', 'cancelled']
type BlockKind = Literal[
    'collapsible',
    'kv_list',
    'table',
    'code',
    'diff',
    'callout',
    'spoiler',
    'custom',
]
type CalloutTone = Literal['info', 'warning', 'error', 'success']
type ActionKind = Literal['decision', 'link', 'copy']
type ActionStyle = Literal['default', 'primary', 'danger']
type MessageUrgency = Literal['silent', 'normal', 'urgent']


class SentMessage(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    external_id: str


class DeliveredMessage(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    external_id: str
    artifact_index: int | None = None


class ChannelCapabilities(BaseModel):
    outbox_delivery: bool = False
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    inline_buttons: bool = False
    url_buttons: bool = False
    copy_buttons: bool = False
    collapsible_quotes: bool = False
    spoilers: bool = False
    reactions: bool = False
    silent_delivery: bool = False
    protect_content: bool = False
    max_buttons_per_row: int = 3
    max_message_length: int = 4096


class ChannelCapabilitiesContract(ABC):
    @abstractmethod
    def capabilities(self, channel: str) -> ChannelCapabilities: ...


class ChatExclusiveContract(ABC):
    @abstractmethod
    def accepts(self, channel: str) -> bool: ...

    @abstractmethod
    async def run(
        self,
        channel: str,
        chat: str,
        work: Callable[[], Awaitable[None]],
        *,
        thread_key: str = '',
    ) -> bool:
        """Run work exclusively and drain the mailbox; False if the topic stays busy."""


class ContentBlock(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    kind: BlockKind
    title: str | None = None
    body: str = ''
    tone: CalloutTone | None = None
    language: str | None = None
    items: tuple[tuple[str, str], ...] = ()
    headers: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    fallback_markdown: str | None = None


class ActionButton(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    label: str
    kind: ActionKind
    value: str
    style: ActionStyle = 'default'


class MessageOptions(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    urgency: MessageUrgency = 'normal'
    sensitive: bool = False
    blocks: tuple[ContentBlock, ...] = ()
    actions: tuple[ActionButton, ...] = ()
    reply_to: str | None = None


class InboundAttachment(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    kind: AttachmentKind
    mime: str
    reference: str
    unique: str
    name: str | None = None
    duration: int | None = None
    height: int | None = None
    size: int | None = None
    width: int | None = None


# NOTE: the bytes ride along because a transport cannot reach the blob store; the blob
# id is what a channel hands out when the bytes travel by another request
class ReplyArtifact(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    blob: str
    kind: ArtifactKind
    mime: str
    size: int
    data: bytes
    name: str | None = None


class InboundCommand(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    name: str
    args: str = ''


class InboundMessage(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    channel: str
    chat: str
    event: str
    id: str
    kind: str
    text: str
    attachments: tuple[InboundAttachment, ...] = ()
    command: InboundCommand | None = None
    user: str | None = None
    language_code: str | None = None
    private: bool = False
    reply_to: str | None = None
    reply_text: str | None = None
    supergroup: bool = Field(default=False, exclude_if=not_)
    reply_bot: str | None = Field(default=None, exclude_if=not_)
    callback_query_id: str | None = None
    decision_label: str | None = None
    # Shared groups keep the conversation on channel and receive updates on bot_channel.
    bot_channel: str | None = Field(default=None, exclude_if=not_)
    room_channels: tuple[str, ...] = Field(default=(), exclude_if=not_)
    addressed: bool = Field(default=False, exclude_if=not_)
    interaction_id: UUID | None = None
    interaction_choice_index: int | None = None
    # NOTE: v0.16 refuses unknown fields, so only a message in a topic stores this one
    thread_key: str = Field(default='', exclude_if=not_)


class ChannelMessageHandlerContract(ABC):
    @abstractmethod
    async def answer_callback(self, channel: str, callback_query_id: str) -> None: ...

    @abstractmethod
    async def handle(self, message: InboundMessage) -> bool | None: ...


class ChannelReplyContract(ABC):
    @abstractmethod
    async def bind_events(self, events: tuple[UUID, ...]) -> bool: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    def messages(self) -> tuple[str, ...]: ...

    @abstractmethod
    async def bind_delivery(
        self,
        callback: Callable[[Sequence[DeliveredMessage]], Awaitable[None]],
    ) -> None: ...

    @abstractmethod
    async def start(self) -> None:
        """The channel accepted the turn, before preparing its input."""
        ...

    @abstractmethod
    async def abandon(self) -> None: ...

    @abstractmethod
    async def finish(self) -> None: ...

    @abstractmethod
    async def on_artifact(self, artifact: ReplyArtifact) -> None: ...

    @abstractmethod
    async def on_routed(self, agent: str) -> None: ...

    @abstractmethod
    async def on_run(self, run: UUID) -> None:
        """The turn is this run, which its reader may steer or cancel by id."""

    @abstractmethod
    async def on_notice(self, notice: Notice) -> None: ...

    @abstractmethod
    async def on_text(self, fragment: str) -> None: ...

    @abstractmethod
    async def on_tool(self, name: str, phase: ToolPhase) -> None: ...

    @abstractmethod
    async def unfinished(self, ending: TurnEnding) -> None: ...


class ChannelResolverContract(ABC):
    @abstractmethod
    def resolve(self, kind: str, credential: str) -> str | None: ...


class ChannelGatewayContract(ABC):
    @abstractmethod
    async def answer_callback(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None: ...

    @abstractmethod
    async def abandon(self, message: InboundMessage) -> None: ...

    @abstractmethod
    async def acknowledge(self, message: InboundMessage) -> None: ...

    @abstractmethod
    async def fetch(self, attachment: InboundAttachment) -> bytes: ...

    @abstractmethod
    def reply(self, message: InboundMessage) -> ChannelReplyContract: ...


# NOTE: a channel holds the credential, the transport knows what to build from it
class ChannelGatewayFactoryContract(ABC):
    @abstractmethod
    def gateway(self, token: SecretStr) -> ChannelGatewayContract: ...


class ChannelMenuContract(ABC):
    @abstractmethod
    async def set_commands(
        self,
        chat: str,
        member: str | None,
        commands: tuple[tuple[str, str], ...],
        language: str = '',
    ) -> None: ...

    @abstractmethod
    async def delete_commands(
        self,
        chat: str,
        member: str | None,
        language: str = '',
    ) -> None: ...


class ChannelNotifierContract(ABC):
    durable: bool = False

    @abstractmethod
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
        *,
        event_id: UUID | None = None,
    ) -> None: ...

    @abstractmethod
    async def delete(
        self,
        channel: str,
        chat: str,
        message_id: str,
        *,
        event_id: UUID | None = None,
    ) -> None: ...

    @abstractmethod
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
        *,
        event_id: UUID | None = None,
        thread_key: str = '',
    ) -> SentMessage | None: ...

    @abstractmethod
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None: ...

    @abstractmethod
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
        *,
        thread_key: str = '',
    ) -> bool:
        """Send a file; False when the channel takes no file that large."""

    @abstractmethod
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
        *,
        event_id: UUID | None = None,
    ) -> None:
        """Replace the buttons under a sent message; no actions removes them all."""


class MessageNotSentError(Exception):
    pass


class MessageDeliveryUncertainError(Exception):
    pass


class ChannelError(Exception):
    pass


class MessageMutationUnavailableError(Exception):
    pass


class DeliveryReceiptContract(ABC):
    @abstractmethod
    async def settled(self, session: AsyncSession, event: UUID) -> None: ...


class CommandPrivacyContract(ABC):
    @abstractmethod
    def sensitive_input(self, text: str) -> bool: ...


class StoredAttachment(InboundAttachment):
    """Media already bound to this input by a previous claim."""

    blob: UUID | None
    transcript: str


class TurnInputsContract(ABC):
    @abstractmethod
    async def enqueue(self, message: InboundMessage, agent: str) -> None: ...

    @abstractmethod
    async def load(
        self,
        run: UUID,
    ) -> tuple[tuple[InboundMessage, UUID | None], ...]: ...
