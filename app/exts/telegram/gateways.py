from typing import override

from pydantic import JsonValue, SecretStr

from app.contracts.channels import (
    ATTACHMENT_LIMITS,
    ChannelGatewayContract,
    ChannelGatewayFactoryContract,
    ChannelMenuContract,
    ChannelReplyContract,
    InboundAttachment,
    InboundMessage,
)
from lib.http import HTTPClientContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .clients import TelegramClient


class TelegramGateway(ChannelGatewayContract, ChannelMenuContract):
    logger: Logger
    client: TelegramClient
    clock: ClockContract

    def __init__(
        self,
        client: TelegramClient,
        clock: ClockContract,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='telegram')
        self.client = client
        self.clock = clock

    @override
    async def abandon(self, message: InboundMessage) -> None:
        raise NotImplementedError('Visible replies require the delivery outbox')

    @override
    async def answer_callback(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        if text is None and not show_alert:
            await self.client.answer_callback_query(callback_query_id)
        else:
            await self.client.answer_callback_query(callback_query_id, text, show_alert)

    @override
    async def acknowledge(self, message: InboundMessage) -> None:
        if message.callback_query_id is not None:
            await self.answer_callback(message.callback_query_id)

    @override
    async def fetch(self, attachment: InboundAttachment) -> bytes:
        return await self.client.fetch_file(
            attachment.reference,
            ATTACHMENT_LIMITS[attachment.kind],
        )

    @override
    def reply(self, message: InboundMessage) -> ChannelReplyContract:
        raise NotImplementedError('Visible replies require the delivery outbox')

    @override
    async def set_commands(
        self,
        chat: str,
        member: str | None,
        commands: tuple[tuple[str, str], ...],
        language: str = '',
    ) -> None:
        await self.client.set_my_commands(
            commands,
            scope=_command_scope(chat, member),
            language=language,
        )

    @override
    async def delete_commands(
        self,
        chat: str,
        member: str | None,
        language: str = '',
    ) -> None:
        await self.client.delete_my_commands(
            scope=_command_scope(chat, member),
            language=language,
        )


class TelegramGatewayFactory(ChannelGatewayFactoryContract):
    logger: Logger
    clock: ClockContract
    http: HTTPClientContract

    def __init__(
        self,
        http: HTTPClientContract,
        clock: ClockContract,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='telegram')
        self.clock = clock
        self.http = http

    @override
    def gateway(self, token: SecretStr) -> TelegramGateway:
        return TelegramGateway(
            TelegramClient(http=self.http, bot_token=token),
            self.clock,
            logger=self.logger,
        )


def _command_scope(chat: str, member: str | None) -> dict[str, JsonValue]:
    if member is None:
        return {'type': 'chat', 'chat_id': chat}
    return {'type': 'chat_member', 'chat_id': chat, 'user_id': int(member)}
