from typing import override

from app.contracts.channels import (
    ActionButton,
    ChannelCapabilities,
    ChannelCapabilitiesContract,
    ChannelNotifierContract,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.core.rendering import TELEGRAM_CAPABILITIES
from app.features.channels.config import CHANNELS
from app.features.channels.exceptions import ChannelError

from .config import TelegramChannelConfig
from .repositories import TelegramNotifyRepository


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


class TelegramNotifier(ChannelNotifierContract):
    config: HuginnConfig
    repository: TelegramNotifyRepository

    def __init__(
        self,
        config: HuginnConfig,
        repository: TelegramNotifyRepository,
    ) -> None:
        self.config = config
        self.repository = repository

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
    ) -> SentMessage | None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        return await self.repository.send(configured.token, chat, text, options=options)

    @override
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        await self.repository.react(configured.token, chat, message_id, emoji)

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
    ) -> bool:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        return await self.repository.send_file(configured.token, chat, artifact)

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
    ) -> None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        await self.repository.set_actions(configured.token, chat, message_id, actions)

    @override
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
    ) -> None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        await self.repository.edit(configured.token, chat, message_id, text, options)

    @override
    async def delete(self, channel: str, chat: str, message_id: str) -> None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        await self.repository.delete(configured.token, chat, message_id)
