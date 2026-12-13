from collections.abc import Callable
from typing import override
from uuid import uuid4

from structlog.contextvars import bound_contextvars

from app.contracts.channels import (
    ChannelGatewayContract,
    ChannelGatewayFactoryContract,
    ChannelMessageHandlerContract,
    InboundMessage,
)
from app.core.config.registry import HuginnConfig
from app.core.exceptions import AppError
from app.features.channels.config import CHANNELS
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from lib.concurrency import TaskSupervisorContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.temporal import ClockContract, Timer

from .actor import TelegramChatActor
from .config import TelegramChannelConfig

_DEDUPE_TTL = 6 * 60 * 60


class TelegramMessageHandler(ChannelMessageHandlerContract):
    logger: Logger
    actor: TelegramChatActor
    clock: ClockContract
    config: HuginnConfig
    gateways: ChannelGatewayFactoryContract
    redis: RedisContract
    supervisor: TaskSupervisorContract

    def __init__(
        self,
        config: HuginnConfig,
        redis: RedisContract,
        gateways: ChannelGatewayFactoryContract,
        clock: ClockContract,
        actor: TelegramChatActor,
        supervisor: TaskSupervisorContract,
        *,
        logger: Logger,
        identities: Callable[[], IdentityResolutionServiceContract | None] = lambda: (
            None
        ),
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
    ) -> None:
        self.identities = identities
        self.interactions = interactions
        self.logger = logger.bind(component='telegram')
        self.actor = actor
        self.clock = clock
        self.config = config
        self.gateways = gateways
        self.redis = redis
        self.supervisor = supervisor

    def gateway(self, channel: TelegramChannelConfig) -> ChannelGatewayContract:
        return self.gateways.gateway(channel.token)

    @override
    async def answer_callback(self, channel: str, callback_query_id: str) -> None:
        if (config := self._channel(channel)) is None:
            return
        try:
            await self.gateway(config).answer_callback(callback_query_id)
        except Exception:
            self.logger.warning(
                'Could not answer callback %s',
                callback_query_id,
                exc_info=True,
            )

    @override
    async def handle(self, message: InboundMessage) -> None:
        # NOTE: the clock starts here, before dedupe, so the measured acknowledgement
        # covers everything this service does rather than only the vendor call
        timer = self.clock.timer()
        channel = self._channel(message.channel)
        if channel is None:
            self.logger.error('No telegram channel named %s', message.channel)
            return

        if message.callback_query_id is not None and message.interaction_id is None:
            await self._acknowledge(self.gateway(channel), message, timer)

        if not await self._reserve(message):
            if (
                message.interaction_id is not None
                and message.callback_query_id is not None
            ):
                await self._answer_press(
                    self.gateway(channel),
                    message,
                    'Already received',
                    False,
                )
            self.logger.info(
                'Skipping duplicate update %s for %s',
                message.event,
                message.channel,
            )
            return

        if message.interaction_id is not None and not await self._interaction_press(
            self.gateway(channel),
            message,
        ):
            return

        self.supervisor.spawn(self._process(message, channel))

    async def _answer_press(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
        text: str,
        refused: bool,
    ) -> None:
        if message.callback_query_id is None:
            return
        try:
            await gateway.answer_callback(
                message.callback_query_id,
                text=text,
                show_alert=refused,
            )
        except Exception:
            self.logger.warning('Could not answer interaction callback', exc_info=True)

    async def _interaction_press(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
    ) -> bool:
        try:
            service, identities = self.interactions(), self.identities()
            if service is None or identities is None:
                raise InteractionRefusedError('interactions unavailable')
            if (
                message.interaction_id is None
                or message.interaction_choice_index is None
            ):
                raise InteractionRefusedError('invalid choice')
            principal = (
                await identities.resolve(message.kind, message.channel, message.user)
                if message.user is not None
                else None
            )
            account = (
                principal.user_id if isinstance(principal, LinkedPrincipal) else None
            )
            interaction = await service.resolve(
                message.interaction_id,
                account,
                ResponseInput(index=message.interaction_choice_index),
                channel=message.channel,
                chat=message.chat,
                via='button',
            )
        except AppError as error:
            await self._answer_press(gateway, message, error.message, True)
            return False
        except Exception:
            self.logger.exception('Could not resolve interaction press')
            await self._answer_press(gateway, message, 'Could not record answer', True)
            return False
        await self._answer_press(gateway, message, 'Answered', False)
        return interaction.agent is not None or interaction.chat_turn

    async def _abandon(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
    ) -> None:
        try:
            await gateway.abandon(message)
        except Exception:
            self.logger.exception('Could not report the failed turn')

    async def _acknowledge(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
        timer: Timer,
    ) -> None:
        try:
            await gateway.acknowledge(message)
        except Exception as error:
            self.logger.warning(
                'Could not acknowledge %s: %s',
                message.event,
                error,
                exc_info=True,
            )
        else:
            self.logger.info(
                'Acknowledged %s after %.3fs',
                message.event,
                timer.elapsed().total_seconds(),
            )

    def _channel(self, name: str) -> TelegramChannelConfig | None:
        channel = self.config.section(CHANNELS).root.get(name)
        return channel if isinstance(channel, TelegramChannelConfig) else None

    async def _process(
        self,
        message: InboundMessage,
        channel: TelegramChannelConfig,
    ) -> None:
        gateway = self.gateway(channel)
        with bound_contextvars(turn_id=uuid4().hex):
            try:
                await self.actor.handle(channel, message)
            except Exception:
                self.logger.exception('Turn failed for %s', message.channel)
                await self._abandon(gateway, message)

    async def _reserve(self, message: InboundMessage) -> bool:
        key = f'telegram:{message.channel}:{message.event}'
        try:
            async with self.redis.connect() as client:
                return bool(await client.set(key, b'1', nx=True, ex=_DEDUPE_TTL))
        except Exception as error:
            # NOTE: dedupe is best-effort; availability beats exactly-once here
            self.logger.warning(
                'Dedupe unavailable; processing without it: %s',
                error,
                exc_info=True,
            )
            return True
