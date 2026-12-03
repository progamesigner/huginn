from typing import override

from app.contracts.channels import ChannelNotifierContract
from app.core.config.registry import HuginnConfig
from app.features.channels.config import CHANNELS
from app.features.channels.exceptions import ChannelError

from .config import TelegramChannelConfig
from .repositories import TelegramNotifyRepository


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
    async def notify(self, channel: str, chat: str, text: str) -> None:
        configured = self.config.section(CHANNELS).root.get(channel)
        if not isinstance(configured, TelegramChannelConfig):
            raise ChannelError(
                f'channel {channel!r} is not a configured telegram channel',
            )
        await self.repository.send(configured.token, chat, text)
