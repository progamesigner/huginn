import asyncio
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ActionButton,
    ChannelCapabilities,
    ChannelCapabilitiesContract,
    ChannelNotifierContract,
    MessageDeliveryUncertainError,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.core.rendering import TELEGRAM_CAPABILITIES
from app.features.channels.config import CHANNELS

from .config import TelegramChannelConfig
from .outbox import TelegramOutbox

_mutation_deadline = asyncio.timeout


class TelegramCapabilities(ChannelCapabilitiesContract):
    def __init__(self, config: HuginnConfig) -> None:
        self.config = config

    @override
    def capabilities(self, channel: str) -> ChannelCapabilities:
        try:
            configured = self.config.section(CHANNELS).root.get(channel)
        except ConfigError:
            return ChannelCapabilities()
        return (
            TELEGRAM_CAPABILITIES
            if isinstance(configured, TelegramChannelConfig)
            else ChannelCapabilities()
        )


class OutboxNotifier(ChannelNotifierContract):
    durable = True

    def __init__(self, config: HuginnConfig, outbox: TelegramOutbox) -> None:
        self.config = config
        self.outbox = outbox

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
        *,
        event_id: UUID | None = None,
        thread_key: str = '',
    ) -> SentMessage | None:
        event = event_id or await self.outbox.service().publish(
            channel,
            chat,
            text,
            options,
            thread_key=thread_key,
        )
        return await self.outbox.receipt(channel, event)

    @override
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
        *,
        event_id: UUID | None = None,
    ) -> None:
        event_id = event_id or await self.outbox.service().mutate(
            channel,
            chat,
            message_id,
            'revision',
            text=text,
            options=options,
        )
        await self._mutation_receipt(channel, event_id)

    @override
    async def delete(
        self,
        channel: str,
        chat: str,
        message_id: str,
        *,
        event_id: UUID | None = None,
    ) -> None:
        event_id = event_id or await self.outbox.service().mutate(
            channel,
            chat,
            message_id,
            'retraction',
        )
        await self._mutation_receipt(channel, event_id)

    @override
    async def react(self, channel: str, chat: str, message_id: str, emoji: str) -> None:
        event_id = await self.outbox.service().mutate(
            channel,
            chat,
            message_id,
            'reaction',
            emoji=emoji,
        )

        await self.outbox.receipt(channel, event_id)

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
        *,
        event_id: UUID | None = None,
    ) -> None:
        event_id = event_id or await self.outbox.service().mutate(
            channel,
            chat,
            message_id,
            'revision',
            options=MessageOptions(actions=actions),
            actions_only=True,
        )

        await self._mutation_receipt(channel, event_id)

    async def _mutation_receipt(self, channel: str, event_id: UUID) -> None:
        try:
            async with _mutation_deadline(5):
                await self.outbox.receipt(channel, event_id)
        except TimeoutError as error:
            raise MessageDeliveryUncertainError(
                'Change committed; delivery is pending',
            ) from error

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
        *,
        thread_key: str = '',
    ) -> bool:
        event = await self.outbox.service().publish(
            channel,
            chat,
            '',
            artifact=artifact,
            thread_key=thread_key,
        )
        return await self.outbox.receipt(channel, event) is not None
