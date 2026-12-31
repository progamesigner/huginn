from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from telegramify_markdown import convert, utf16_len

from app.contracts.channels import ATTACHMENT_LIMITS, ArtifactKind


class TelegramValue(BaseModel):
    model_config = ConfigDict(extra='ignore', frozen=True, hide_input_in_errors=True)


@dataclass(frozen=True)
class WebhookSpec:
    ack_status: int
    path: str
    reject_status: int
    signature_header: str


@dataclass(frozen=True)
class MessageSpec:
    length_limit: int


@dataclass(frozen=True)
class MediaSpec:
    photo_mime: str
    audio_mime: str


@dataclass(frozen=True)
class UploadSpec:
    file_limit: int
    photo_limit: int
    photo_mimes: frozenset[str]


type Upload = Literal['audio', 'document', 'photo', 'video', 'voice']


@dataclass(frozen=True)
class TypingSpec:
    action: str


WEBHOOK = WebhookSpec(
    ack_status=200,
    path='/webhooks/telegram',
    reject_status=403,
    signature_header='X-Telegram-Bot-Api-Secret-Token',
)
MESSAGE = MessageSpec(
    length_limit=4096,
)
MEDIA = MediaSpec(
    photo_mime='image/jpeg',
    audio_mime='audio/ogg',
)
UPLOAD = UploadSpec(
    file_limit=50 * 1024 * 1024,
    photo_limit=10 * 1024 * 1024,
    photo_mimes=frozenset({'image/jpeg', 'image/png', 'image/webp'}),
)
TYPING = TypingSpec(action='typing')


class User(TelegramValue):
    id: Annotated[int, Field()]
    is_bot: Annotated[bool, Field()]
    first_name: Annotated[str, Field()]
    username: Annotated[str | None, Field()] = None
    language_code: str | None = None


class Chat(TelegramValue):
    id: Annotated[int, Field()]
    type: Annotated[str, Field()]


class PhotoSize(TelegramValue):
    file_id: Annotated[str, Field()]
    file_unique_id: Annotated[str, Field()]
    width: Annotated[int, Field()]
    height: Annotated[int, Field()]
    file_size: Annotated[int | None, Field()] = None


class Voice(TelegramValue):
    file_id: Annotated[str, Field()]
    file_unique_id: Annotated[str, Field()]
    duration: Annotated[int, Field()]
    mime_type: Annotated[str | None, Field()] = None
    file_size: Annotated[int | None, Field()] = None


class Audio(TelegramValue):
    file_id: Annotated[str, Field()]
    file_unique_id: Annotated[str, Field()]
    duration: Annotated[int, Field()]
    mime_type: Annotated[str | None, Field()] = None
    file_size: Annotated[int | None, Field()] = None


class Document(TelegramValue):
    file_id: Annotated[str, Field()]
    file_unique_id: Annotated[str, Field()]
    mime_type: Annotated[str | None, Field()] = None
    file_name: Annotated[str | None, Field()] = None
    file_size: Annotated[int | None, Field()] = None


class MessageEntity(TelegramValue):
    type: Annotated[str, Field()]
    offset: Annotated[int, Field()]
    length: Annotated[int, Field()]
    url: Annotated[str | None, Field()] = None
    language: Annotated[str | None, Field()] = None
    custom_emoji_id: Annotated[str | None, Field()] = None


class InlineKeyboardButton(TelegramValue):
    text: str
    callback_data: str | None = None


class InlineKeyboardMarkup(TelegramValue):
    inline_keyboard: tuple[tuple[InlineKeyboardButton, ...], ...] = ()


class Message(TelegramValue):
    message_id: Annotated[int, Field()]
    date: Annotated[int, Field()]
    chat: Annotated[Chat, Field()]
    from_: Annotated[User | None, Field(alias='from')] = None
    text: Annotated[str | None, Field()] = None
    sender_chat: JsonValue = None
    caption: Annotated[str | None, Field()] = None
    entities: Annotated[tuple[MessageEntity, ...], Field()] = ()
    photo: Annotated[tuple[PhotoSize, ...], Field()] = ()
    audio: Annotated[Audio | None, Field()] = None
    voice: Annotated[Voice | None, Field()] = None
    document: Annotated[Document | None, Field()] = None
    reply_to_message: Annotated[Message | None, Field()] = None
    reply_markup: InlineKeyboardMarkup | None = None
    message_thread_id: int | None = None
    is_topic_message: bool | None = None
    forum_topic_created: JsonValue = None
    forum_topic_edited: JsonValue = None
    forum_topic_closed: JsonValue = None
    forum_topic_reopened: JsonValue = None
    general_forum_topic_hidden: JsonValue = None
    general_forum_topic_unhidden: JsonValue = None
    new_chat_members: JsonValue = None
    left_chat_member: JsonValue = None
    new_chat_title: JsonValue = None
    new_chat_photo: JsonValue = None
    delete_chat_photo: JsonValue = None
    group_chat_created: JsonValue = None
    supergroup_chat_created: JsonValue = None
    message_auto_delete_timer_changed: JsonValue = None
    migrate_to_chat_id: JsonValue = None
    migrate_from_chat_id: JsonValue = None
    pinned_message: JsonValue = None
    video_chat_scheduled: JsonValue = None
    video_chat_started: JsonValue = None
    video_chat_ended: JsonValue = None
    video_chat_participants_invited: JsonValue = None
    boost_added: JsonValue = None

    @property
    def thread_key(self) -> str:
        # NOTE: a thread id alone marks a chain of replies, and Telegram refuses sends to it
        if self.is_topic_message is True and (self.message_thread_id or 0) > 0:
            return str(self.message_thread_id)
        return ''

    @property
    def is_service(self) -> bool:
        return any(
            event is not None
            for event in (
                self.forum_topic_created,
                self.forum_topic_edited,
                self.forum_topic_closed,
                self.forum_topic_reopened,
                self.general_forum_topic_hidden,
                self.general_forum_topic_unhidden,
                self.new_chat_members,
                self.left_chat_member,
                self.new_chat_title,
                self.new_chat_photo,
                self.delete_chat_photo,
                self.group_chat_created,
                self.supergroup_chat_created,
                self.message_auto_delete_timer_changed,
                self.migrate_to_chat_id,
                self.migrate_from_chat_id,
                self.pinned_message,
                self.video_chat_scheduled,
                self.video_chat_started,
                self.video_chat_ended,
                self.video_chat_participants_invited,
                self.boost_added,
            )
        )


Message.model_rebuild()


class CallbackQuery(TelegramValue):
    id: Annotated[str, Field()]
    from_: Annotated[User, Field(alias='from')]
    message: Annotated[Message | None, Field()] = None
    data: Annotated[str | None, Field()] = None


class Update(TelegramValue):
    update_id: Annotated[int, Field()]
    message: Annotated[Message | None, Field()] = None
    edited_message: Annotated[Message | None, Field()] = None
    callback_query: Annotated[CallbackQuery | None, Field()] = None


class File(TelegramValue):
    file_id: Annotated[str, Field()]
    file_unique_id: Annotated[str, Field()]
    file_size: Annotated[int | None, Field()] = None
    file_path: Annotated[str | None, Field()] = None


class BotCommand(TelegramValue):
    command: Annotated[str, Field()]
    description: Annotated[str, Field()]


class WebhookInfo(TelegramValue):
    url: Annotated[str, Field()]
    has_custom_certificate: Annotated[bool, Field()]
    pending_update_count: Annotated[int, Field()]
    allowed_updates: Annotated[tuple[str, ...], Field()] = ()
    last_error_date: Annotated[int | None, Field()] = None
    last_error_message: Annotated[str | None, Field()] = None
    max_connections: Annotated[int | None, Field()] = None


class TelegramResponse(TelegramValue):
    ok: Annotated[bool, Field()]
    result: Annotated[JsonValue, Field()]


def clip_entities(
    entities: Sequence[MessageEntity],
    start: int,
    end: int,
) -> tuple[MessageEntity, ...]:
    bounded = [
        (entity, max(entity.offset, start), min(entity.offset + entity.length, end))
        for entity in entities
    ]
    return tuple(
        entity.model_copy(
            update={'offset': begin - start, 'length': finish - begin},
        )
        for entity, begin, finish in bounded
        if finish > begin
    )


def render(markdown: str) -> tuple[str, tuple[MessageEntity, ...]]:
    text, entities = convert(markdown, latex_escape=True)
    return text, tuple(
        MessageEntity(
            type=entity.type,
            offset=entity.offset,
            length=entity.length,
            url=entity.url,
            language=entity.language,
            custom_emoji_id=entity.custom_emoji_id,
        )
        for entity in entities
    )


def split(
    text: str,
    entities: Sequence[MessageEntity],
    limit: int,
) -> list[tuple[str, tuple[MessageEntity, ...]]]:
    offsets = utf16_offsets(text)
    quotes = tuple(
        entity
        for entity in entities
        if entity.type == 'expandable_blockquote' and entity.length <= limit
    )
    chunks = []
    start = 0
    while offsets[-1] - offsets[start] > limit:
        # NOTE: the floor only matters when one character is wider than the whole budget,
        # which cannot happen at the vendor's limit but would otherwise spin forever
        edge = max(bisect_right(offsets, offsets[start] + limit) - 1, start + 1)
        window = text[start:edge]
        cut = window.rfind('\n')
        if cut <= 0:
            cut = window.rfind(' ')

        head = start + cut if cut > 0 else edge
        next_start = len(text) - len(text[head:].lstrip()) if cut > 0 else head
        for entity in quotes:
            if entity.offset < offsets[head] < entity.offset + entity.length:
                if entity.offset > offsets[start]:
                    next_start = bisect_right(offsets, entity.offset) - 1
                    previous_end = max(
                        (
                            quote.offset + quote.length
                            for quote in quotes
                            if quote.offset + quote.length <= entity.offset
                        ),
                        default=offsets[start],
                    )
                    head = max(
                        start + 1,
                        bisect_right(offsets, previous_end) - 1,
                        len(text[:next_start].rstrip()),
                    )
                else:
                    head = bisect_right(offsets, entity.offset + entity.length) - 1
                    next_start = head
            elif offsets[head] <= entity.offset < offsets[next_start]:
                next_start = bisect_right(offsets, entity.offset) - 1
        chunks.append(
            (text[start:head], clip_entities(entities, offsets[start], offsets[head])),
        )
        # NOTE: a soft cut skips separators; quote boundaries retain their own whitespace.
        start = next_start

    chunks.append((text[start:], clip_entities(entities, offsets[start], offsets[-1])))
    return chunks


def select_photo(
    photos: Sequence[PhotoSize],
    limit: int = ATTACHMENT_LIMITS['image'],
) -> PhotoSize | None:
    fitting = [
        photo for photo in photos if photo.file_size is None or photo.file_size <= limit
    ]
    return max(fitting, key=lambda photo: photo.width * photo.height, default=None)


def utf16_offsets(text: str) -> tuple[int, ...]:
    return tuple(accumulate((utf16_len(character) for character in text), initial=0))


# NOTE: the mime picks the method, not the kind alone -- telegram plays only ogg/opus
# as a voice note and shows only a few image formats inline
def select_upload(kind: ArtifactKind, mime: str) -> Upload:
    match kind:
        case 'image' if mime in UPLOAD.photo_mimes:
            return 'photo'
        case 'audio' if mime == MEDIA.audio_mime:
            return 'voice'
        case 'audio':
            return 'audio'
        case 'video':
            return 'video'
        case _:
            return 'document'


def upload_limit(upload: Upload) -> int:
    return UPLOAD.photo_limit if upload == 'photo' else UPLOAD.file_limit
