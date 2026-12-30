import json
import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, TypedDict

import httpx2
from pydantic import JsonValue

from app.contracts.channels import (
    ArtifactKind,
    MessageDeliveryUncertainError,
    MessageNotSentError,
    MessageOptions,
    ReplyArtifact,
)
from app.core.rendering import build_telegram_reply_markup

from .clients import TelegramClient
from .rendering import render_message
from .types import (
    MESSAGE,
    TYPING,
    MessageEntity,
    clip_entities,
    select_upload,
    upload_limit,
    utf16_offsets,
)

_PARAGRAPHS = re.compile(r'\n[^\S\n]*\n(?:[^\S\n]*\n)*')
_SENTENCES = re.compile(r'[。\uff01？!?][^\S\n]*|\.(?:[^\S\n]+|$)')


_REACTION = 'setMessageReaction'


def enrollment_reaction(
    chat: str,
    message: int,
    accepted: bool,
) -> dict[str, JsonValue]:
    return {
        'method': _REACTION,
        'chat_id': chat,
        'message_id': message,
        'reaction': [{'type': 'emoji', 'emoji': '👍' if accepted else '👎'}],
    }


@dataclass(frozen=True)
class TextPart:
    text: str
    entities: tuple[MessageEntity, ...]
    send: bool


def split_text(
    text: str,
    entities: Sequence[MessageEntity] = (),
    limit: int = MESSAGE.length_limit,
) -> tuple[TextPart, ...]:
    if limit < 2:
        raise ValueError('The limit must fit a UTF-16 surrogate pair')
    offsets = utf16_offsets(text)
    quotes = [
        entity
        for entity in entities
        if entity.type == 'expandable_blockquote' and entity.length <= limit
    ]
    parts = []
    start = 0
    while start < len(text):
        edge = bisect_right(offsets, offsets[start] + limit) - 1
        end = edge
        if edge < len(text):
            paragraph_matches = list(
                _PARAGRAPHS.finditer(text, start, min(len(text), edge + limit)),
            )
            paragraphs = [match for match in paragraph_matches if match.end() <= edge]
            boundaries = list(_SENTENCES.finditer(text, start, edge))
            if paragraphs:
                end = paragraphs[-1].end()
            elif boundaries:
                end = boundaries[-1].end()
            crossing = next(
                (
                    match
                    for match in paragraph_matches
                    if start < match.start() < edge < match.end()
                ),
                None,
            )
            if crossing is not None and end > crossing.start():
                end = crossing.start()
            for quote in quotes:
                if quote.offset < offsets[end] < quote.offset + quote.length:
                    if quote.offset > offsets[start]:
                        end = bisect_right(offsets, quote.offset) - 1
                    else:
                        end = bisect_right(offsets, quote.offset + quote.length) - 1
                    break
        chunk = text[start:end]
        parts.append(
            TextPart(
                text=chunk,
                entities=clip_entities(entities, offsets[start], offsets[end]),
                send=bool(chunk.strip()),
            ),
        )
        start = end
    return tuple(parts)


class TextPlan(TypedDict):
    operation: Literal['message']
    payload: dict[str, JsonValue]


def plan_text(
    text: str,
    options: MessageOptions,
    *,
    plain: bool = False,
) -> tuple[TextPlan, ...]:
    rendered, entities = (text, ()) if plain else render_message(text, options.blocks)
    parts = [part for part in split_text(rendered, entities) if part.send]
    plans = []
    for index, part in enumerate(parts):
        payload = dict[str, JsonValue](
            text=part.text,
            entities=[
                entity.model_dump(mode='json', exclude_none=True)
                for entity in part.entities
            ],
            disable_notification=options.urgency == 'silent',
            protect_content=options.sensitive,
        )
        if options.reply_to is not None and index == 0:
            payload['reply_parameters'] = {
                'message_id': int(options.reply_to),
                'allow_sending_without_reply': True,
            }
        if options.actions and index == len(parts) - 1:
            payload['reply_markup'] = build_telegram_reply_markup(options.actions)
        plans.append(TextPlan(operation='message', payload=payload))
    return tuple(plans)


def _description(error: httpx2.HTTPStatusError) -> str:
    try:
        body = error.response.json()
    except ValueError:
        return ''
    return str(body.get('description', '')).lower() if isinstance(body, dict) else ''


def upload_fits(kind: ArtifactKind, mime: str, size: int) -> bool:
    return size <= upload_limit(select_upload(kind, mime))


class TelegramDeliveryTransport:
    def __init__(self, client: TelegramClient) -> None:
        self.client = client

    async def send(
        self,
        operation: str,
        payload: dict[str, JsonValue],
        *,
        request_timeout_s: float,
        artifact: ReplyArtifact | None = None,
    ) -> str | None:
        methods = {
            'message': 'sendMessage',
            'edit': 'editMessageText',
            'actions': 'editMessageReplyMarkup',
            'delete': 'deleteMessage',
            'reaction': _REACTION,
        }
        files = None
        if operation == 'artifact':
            if artifact is None:
                raise MessageNotSentError('MissingArtifact')
            upload = select_upload(artifact.kind, artifact.mime)
            if len(artifact.data) > upload_limit(upload):
                raise MessageNotSentError('ArtifactTooLarge')
            method = {
                'audio': 'sendAudio',
                'document': 'sendDocument',
                'photo': 'sendPhoto',
                'video': 'sendVideo',
                'voice': 'sendVoice',
            }[upload]
            payload = {
                key: json.dumps(value) if isinstance(value, (dict, list)) else value
                for key, value in payload.items()
            }
            files = dict[str, tuple[str, bytes, str]](
                {
                    upload: (
                        artifact.name or artifact.kind,
                        artifact.data,
                        artifact.mime,
                    ),
                },
            )
        else:
            method = methods[operation]
        try:
            try:
                response = await self.client._request(
                    self.client.base_url,
                    method,
                    payload,
                    files=files,
                    attempts=1,
                    request_timeout_s=request_timeout_s,
                )
            except httpx2.HTTPStatusError as error:
                # NOTE: the topic is gone; the main chat must not get its messages instead
                if (
                    error.response.status_code == 400
                    and 'message_thread_id' in payload
                    and 'message thread not found' in _description(error)
                ):
                    raise MessageNotSentError('ThreadNotFound') from error
                if (
                    operation not in ('message', 'edit')
                    or not payload.get('entities')
                    or error.response.status_code != 400
                ):
                    raise
                response = await self.client._request(
                    self.client.base_url,
                    method,
                    {key: value for key, value in payload.items() if key != 'entities'},
                    attempts=1,
                    request_timeout_s=request_timeout_s,
                )
        except httpx2.HTTPStatusError as error:
            if (
                operation in ('edit', 'actions', 'delete')
                and error.response.status_code == 400
            ):
                description = _description(error)
                if 'not modified' in description or (
                    operation == 'delete' and 'not found' in description
                ):
                    return None
            raise
        try:
            parsed = json.loads(response)
            if isinstance(parsed, dict) and parsed.get('ok') is True:
                if operation not in ('message', 'artifact'):
                    return None
                result = parsed.get('result')
                identifier = (
                    result.get('message_id') if isinstance(result, dict) else None
                )
                if type(identifier) is int and identifier > 0:
                    return str(identifier)
        except ValueError, TypeError:
            pass
        raise MessageDeliveryUncertainError('TelegramReceiptInvalid')


async def send_typing(
    client: TelegramClient,
    chat: str,
    thread_key: str = '',
) -> None:
    await client.send_chat_action(
        chat,
        TYPING.action,
        int(thread_key) if thread_key else None,
    )
