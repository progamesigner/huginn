import hashlib
from collections.abc import Iterator
from typing import Annotated

from pydantic import ValidationError

from app.contracts.channels import (
    ChannelMessageHandlerContract,
    ChannelResolverContract,
    InboundAttachment,
    InboundCommand,
    InboundMessage,
)
from app.core.dependencies import Provide
from lib.observability import Logger
from lib.router import Depends, Header, Request, Response, Router

from .types import MEDIA, WEBHOOK, CallbackQuery, Message, Update, select_photo

_KIND = 'telegram'
_COMMAND_ENTITY = 'bot_command'
_COMMAND_MENTION = '@'
_COMMAND_PREFIX = '/'
_DIGEST_WIDTH = 12
# NOTE: the only button press acted on today; any other is dropped, never run as a command
_PRESSABLE = frozenset({'cancel'})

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


def _inbound(channel: str, body: bytes, *, logger: Logger) -> InboundMessage | None:
    try:
        update = Update.model_validate_json(body)
    except ValidationError as error:
        logger.error(
            'Discarding unparseable telegram update sha256 %s: %s: %r',
            _digest(body),
            error,
            body,
        )
        return None

    if update.callback_query is not None:
        return _pressed(channel, update, update.callback_query, logger=logger)
    message = update.message
    if message is None:
        # NOTE: an update with no message carries nothing the app can act on
        logger.info('Discarding telegram update %s without a message', update.update_id)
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
        user=None if message.from_ is None else str(message.from_.id),
        reply_to=None if replied is None else str(replied.message_id),
        reply_text=(
            None if replied is None else (replied.text or replied.caption or None)
        ),
    )


def _pressed(
    channel: str,
    update: Update,
    query: CallbackQuery,
    *,
    logger: Logger,
) -> InboundMessage | None:
    """A button press, as the command its data spells, from the message that bore it."""
    message, data = query.message, query.data or ''
    name, _, args = data.removeprefix(_COMMAND_PREFIX).partition(' ')
    if (
        message is None
        or not data.startswith(_COMMAND_PREFIX)
        or name not in _PRESSABLE
    ):
        logger.info('Discarding telegram button press %s', update.update_id)
        return None
    return InboundMessage(
        channel=channel,
        chat=str(message.chat.id),
        event=str(update.update_id),
        id=str(message.message_id),
        kind=_KIND,
        private=message.chat.type == 'private',
        text=data,
        command=InboundCommand(name=name, args=args.strip()),
        user=str(query.from_.id),
        callback_query_id=query.id,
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
        return Response(status_code=WEBHOOK.reject_status)

    logger.info(
        'Received telegram webhook for %s: %d bytes sha256 %s',
        channel,
        len(body),
        _digest(body),
    )

    if (message := _inbound(channel, body, logger=logger)) is not None:
        await handler.handle(message)

    return Response(status_code=WEBHOOK.ack_status)
