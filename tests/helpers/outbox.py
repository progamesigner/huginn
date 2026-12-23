from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from pydantic import JsonValue, SecretStr

from app.contracts.channels import (
    InboundMessage,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.contracts.notices import Notice
from app.core.rendering import build_telegram_reply_markup
from app.exts.telegram.clients import TelegramClient
from app.exts.telegram.delivery import TelegramDeliveryTransport, send_typing
from app.features.channels.telegram.gateways import BufferedReply
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.conversations.outbox import OutboxService
from app.features.notices.rendering import render_notice
from tests.helpers.http import MockHTTP


def memory_outbox(http: MockHTTP, bot: str = 'bot-token') -> MagicMock:
    outbox = MagicMock(spec=TelegramOutbox)
    service = MagicMock(spec=OutboxService)
    queued = dict[UUID, tuple[str, str, ReplyArtifact | None, InboundMessage | None]]()
    client = TelegramClient(http=http.manager(), bot_token=SecretStr(bot))

    async def publish(
        channel: str,
        chat: str,
        text: str | Notice,
        options: MessageOptions | None = None,
        *,
        source: InboundMessage | None = None,
        artifact: ReplyArtifact | None = None,
        agent: str | None = None,
        help_menu: dict[str, JsonValue] | None = None,
    ) -> UUID:
        event = uuid4()
        # NOTE: only notices quote their source, like DeliveryRepository.prepare
        queued[event] = (
            chat,
            render_notice(text, 'en') if isinstance(text, Notice) else text,
            artifact,
            source if isinstance(text, Notice) else None,
        )
        await receipt(channel, event)
        return event

    async def receipt(channel: str, event: UUID) -> SentMessage | None:
        chat, text, artifact, source = queued[event]
        payload = dict[str, JsonValue]({'chat_id': chat})
        if artifact is None:
            payload['text'] = text
        if source and source.id:
            payload['reply_parameters'] = {
                'message_id': source.id,
                'allow_sending_without_reply': True,
            }
        external = await TelegramDeliveryTransport(client).send(
            'artifact' if artifact else 'message',
            payload,
            request_timeout_s=30,
            artifact=artifact,
        )
        return SentMessage(external_id=external) if external else None

    async def mutate(
        channel: str,
        chat: str,
        external: str,
        kind: str,
        *,
        options: MessageOptions | None = None,
        actions_only: bool = False,
    ) -> UUID:
        if kind != 'revision' or not actions_only or options is None:
            raise NotImplementedError
        await TelegramDeliveryTransport(client).send(
            'actions',
            {
                'chat_id': chat,
                'message_id': external,
                'reply_markup': build_telegram_reply_markup(options.actions),
            },
            request_timeout_s=30,
        )
        return uuid4()

    async def typing(channel: str, chat: str, thread_key: str = '') -> None:
        await send_typing(client, chat)

    service.publish = AsyncMock(side_effect=publish)
    service.mutate = AsyncMock(side_effect=mutate)
    outbox.service = MagicMock(return_value=service)
    outbox.receipt = AsyncMock(side_effect=receipt)
    outbox.typing = AsyncMock(side_effect=typing)
    outbox.start = AsyncMock()
    outbox.dispose = AsyncMock()
    return outbox


def buffered_reply(http: MockHTTP, chat: str = '5') -> BufferedReply:
    from app.features.channels.telegram.gateways import BufferedReply

    return BufferedReply(
        memory_outbox(http, 'telegram-token'),
        InboundMessage(
            channel='support_bot',
            chat=chat,
            id='1',
            event='1',
            kind='message',
            text='input',
        ),
    )
