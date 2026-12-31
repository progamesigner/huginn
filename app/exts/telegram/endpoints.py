import hashlib
import re
from collections.abc import Iterator
from typing import Annotated
from uuid import UUID

from pydantic import ValidationError

from app.contracts.channels import (
    DECISION_DONE,
    ChannelMessageHandlerContract,
    ChannelResolverContract,
    InboundAttachment,
    InboundCommand,
    InboundMessage,
)
from app.core.codespaces import Code
from app.core.dependencies import Provide
from app.core.renderers import problem_response
from lib.observability import Logger
from lib.router import Depends, Header, JSONResponse, Request, Response, Router

from .delivery import enrollment_reaction
from .types import (
    MEDIA,
    WEBHOOK,
    CallbackQuery,
    Message,
    Update,
    select_photo,
)

_KIND = 'telegram'
_COMMAND_ENTITY = 'bot_command'
_COMMAND_MENTION = '@'
_COMMAND_PREFIX = '/'
_DIGEST_WIDTH = 12
# NOTE: all other button values are plain text, even when they start with a slash
_PRESSABLE = frozenset({'cancel', 'resume'})

router = Router()


def _attachments(message: Message, *, logger: Logger) -> Iterator[InboundAttachment]:
    if (photo := select_photo(message.photo)) is not None:
        yield InboundAttachment(
            kind='image',
            mime=MEDIA.photo_mime,
            reference=photo.file_id,
            unique=photo.file_unique_id,
            height=photo.height,
            size=photo.file_size,
            width=photo.width,
        )
    elif message.photo:
        logger.warning(
            'Every size of photo message %s is over the limit',
            message.message_id,
        )

    for sound in (message.voice, message.audio):
        if sound is not None:
            yield InboundAttachment(
                kind='audio',
                mime=sound.mime_type or MEDIA.audio_mime,
                reference=sound.file_id,
                unique=sound.file_unique_id,
                duration=sound.duration,
                size=sound.file_size,
            )

    if (document := message.document) is not None:
        yield InboundAttachment(
            kind='document',
            mime=document.mime_type or 'application/octet-stream',
            reference=document.file_id,
            unique=document.file_unique_id,
            name=document.file_name,
            size=document.file_size,
        )


def _command(message: Message) -> InboundCommand | None:
    text = message.text or ''
    entity = next(
        (
            entity
            for entity in message.entities
            if entity.type == _COMMAND_ENTITY and entity.offset == 0
        ),
        None,
    )
    if entity is None:
        return None

    name = text[: entity.length].removeprefix(_COMMAND_PREFIX)

    return InboundCommand(
        name=name.partition(_COMMAND_MENTION)[0].lower(),
        args=text[entity.length :].strip(),
    )


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:_DIGEST_WIDTH]


def _update(body: bytes, *, logger: Logger) -> Update | None:
    try:
        return Update.model_validate_json(body)
    except ValidationError as error:
        logger.error(
            'Discarding unparseable telegram update sha256 %s: %s: %r',
            _digest(body),
            error,
            body,
        )
        return None


def _inbound(channel: str, body: bytes, *, logger: Logger) -> InboundMessage | None:
    update = _update(body, logger=logger)
    return None if update is None else _message(channel, update, logger=logger)


def _message(channel: str, update: Update, *, logger: Logger) -> InboundMessage | None:
    if update.callback_query is not None:
        return _pressed(channel, update, update.callback_query, logger=logger)
    message = update.message
    if message is None:
        # NOTE: an update with no message carries nothing the app can act on
        logger.info('Discarding telegram update %s without a message', update.update_id)
        return None
    # Telegram may supply a placeholder bot identity when a person speaks as a chat.
    sender = message.from_ if message.sender_chat is None else None
    if sender is not None and sender.is_bot:
        return None
    if message.is_service:
        logger.info('Discarding telegram service message %s', update.update_id)
        return None

    replied = message.reply_to_message
    return InboundMessage(
        channel=channel,
        chat=str(message.chat.id),
        event=str(update.update_id),
        id=str(message.message_id),
        kind=_KIND,
        private=message.chat.type == 'private',
        text=message.text or message.caption or '',
        attachments=tuple(_attachments(message, logger=logger)),
        command=_command(message),
        user=None if sender is None else str(sender.id),
        language_code=sender.language_code if sender else None,
        reply_to=None if replied is None else str(replied.message_id),
        supergroup=message.chat.type == 'supergroup' and replied is not None,
        reply_bot=replied.from_.username
        if replied and replied.from_ and replied.from_.is_bot
        else None,
        reply_text=(
            None if replied is None else (replied.text or replied.caption or None)
        ),
        thread_key=message.thread_key,
    )


def _pressed(
    channel: str,
    update: Update,
    query: CallbackQuery,
    *,
    logger: Logger,
) -> InboundMessage | None:
    """A press is a text reply unless it names a pressable command."""
    message, data = query.message, query.data or ''
    name, _, args = data.removeprefix(_COMMAND_PREFIX).partition(' ')
    if message is None or not data or query.from_.is_bot:
        logger.info('Discarding telegram button press %s', update.update_id)
        return None
    if data == DECISION_DONE:
        return None
    command = (
        InboundCommand(name=name, args=args.strip())
        if data.startswith(_COMMAND_PREFIX) and name in _PRESSABLE
        else None
    )
    interaction = re.fullmatch(r'i:([0-9a-fA-F]{32}):([0-9])', data)
    return InboundMessage(
        interaction_id=UUID(hex=interaction[1]) if interaction is not None else None,
        interaction_choice_index=int(interaction[2])
        if interaction is not None
        else None,
        channel=channel,
        chat=str(message.chat.id),
        event=str(update.update_id),
        id=str(message.message_id),
        kind=_KIND,
        private=message.chat.type == 'private',
        text=data,
        command=command,
        reply_to=str(message.message_id) if command is None else None,
        reply_text=(message.text or message.caption or None)
        if command is None
        else None,
        user=str(query.from_.id),
        language_code=query.from_.language_code,
        callback_query_id=query.id,
        thread_key=message.thread_key,
        decision_label=next(
            (
                button.text
                for row in message.reply_markup.inline_keyboard
                for button in row
                if button.callback_data == data
            ),
            data,
        )
        if message.reply_markup is not None
        else data,
    )


@router.post(WEBHOOK.path)
async def telegram_webhook(
    request: Request,
    resolver: Annotated[
        ChannelResolverContract,
        Depends(Provide(ChannelResolverContract)),
    ],
    handler: Annotated[
        ChannelMessageHandlerContract,
        Depends(Provide(ChannelMessageHandlerContract)),
    ],
    logger: Annotated[Logger, Depends(Provide(Logger))],
    secret: Annotated[
        str | None,
        Header(alias=WEBHOOK.signature_header),
    ] = None,
) -> Response:
    body = await request.body()
    channel = None if secret is None else resolver.resolve(_KIND, secret)
    if channel is None:
        return problem_response(
            request,
            WEBHOOK.reject_status,
            Code.UNAUTHORIZED,
            'Invalid webhook secret',
        )

    logger.info(
        'Received telegram webhook for %s: %d bytes sha256 %s',
        channel,
        len(body),
        _digest(body),
    )

    if (update := _update(body, logger=logger)) is not None:
        if (message := _message(channel, update, logger=logger)) is not None:
            result = await handler.handle(message)
            if isinstance(result, bool):
                return JSONResponse(
                    enrollment_reaction(message.chat, int(message.id), result),
                )
        elif update.callback_query is not None:
            await handler.answer_callback(channel, update.callback_query.id)

    return Response(status_code=WEBHOOK.ack_status)
