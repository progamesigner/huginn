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
from app.contracts.notices import Notice
from app.core.config.registry import HuginnConfig
from app.core.exceptions import AppError
from app.core.history import resolve_time_zone
from app.core.localization import config_localization_defaults, resolve_locale
from app.features.channels.config import CHANNELS
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal, Principal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction, ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.notices.providers import render_text
from lib.concurrency import TaskSupervisorContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.temporal import ClockContract, Timer

from .actor import TelegramChatActor
from .config import TelegramChannelConfig
from .inbox import TelegramInbox
from .menus import TelegramMenuService


class TelegramMessageHandler(ChannelMessageHandlerContract):
    logger: Logger
    actor: TelegramChatActor
    clock: ClockContract
    config: HuginnConfig
    gateways: ChannelGatewayFactoryContract
    inbox: TelegramInbox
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
        menus: TelegramMenuService | None = None,
        identities: Callable[[], IdentityResolutionServiceContract | None] = lambda: (
            None
        ),
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
    ) -> None:
        self.menus = menus
        self.identities = identities
        self.interactions = interactions
        self.logger = logger.bind(component='telegram')
        self.actor = actor
        self.clock = clock
        self.config = config
        self.gateways = gateways
        self.inbox = TelegramInbox(redis, logger=self.logger)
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

        if self.menus is not None:
            self.menus.schedule(channel, message)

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
                    Notice(code='callback.duplicate'),
                    False,
                )
            self.logger.info(
                'Skipping duplicate update %s for %s',
                message.event,
                message.channel,
            )
            return

        if message.interaction_id is not None:
            interaction = await self._interaction_press(self.gateway(channel), message)
            if interaction is None:
                await self.inbox.settle((message,))
                return
            # NOTE: Telegram leaves the topic out of a press on a message it no longer shows
            message = message.model_copy(update={'thread_key': interaction.thread_key})

        self.supervisor.spawn(self._process(message, channel))

    async def _answer_press(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
        notice: Notice,
        refused: bool,
        principal: Principal | None = None,
    ) -> None:
        if message.callback_query_id is None:
            return
        try:
            identities = self.identities()
            if principal is None and identities and message.user:
                principal = await identities.resolve(
                    message.kind,
                    message.channel,
                    message.user,
                )
            default_locale, default_zone = config_localization_defaults(self.config)
            locale = resolve_locale(
                principal.locale if isinstance(principal, LinkedPrincipal) else None,
                message.language_code,
                default_locale,
            )
            zone = resolve_time_zone(
                principal.time_zone if isinstance(principal, LinkedPrincipal) else None,
                default_zone,
            ).key
            await gateway.answer_callback(
                message.callback_query_id,
                text=render_text(notice.code, notice.params, locale, zone),
                show_alert=refused,
            )
        except Exception:
            self.logger.warning('Could not answer interaction callback', exc_info=True)

    async def _interaction_press(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
    ) -> Interaction | None:
        """The answered interaction, when its answer starts a turn."""
        principal = None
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
            if identities and message.user and message.language_code:
                await identities.observe_language(
                    message.kind,
                    message.channel,
                    message.user,
                    message.language_code,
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
            await self._answer_press(
                gateway,
                message,
                Notice(
                    code='callback.'
                    + (
                        error.reason
                        if isinstance(error, InteractionRefusedError)
                        else 'refused'
                    ),
                ),
                True,
                principal,
            )
            return None
        except Exception:
            self.logger.exception('Could not resolve interaction press')
            await self._answer_press(
                gateway,
                message,
                Notice(code='callback.failed'),
                True,
                principal,
            )
            return None
        await self._answer_press(
            gateway,
            message,
            Notice(code='callback.answered'),
            False,
            principal,
        )
        starts = interaction.agent is not None or interaction.chat_turn
        return interaction if starts else None

    async def _abandon(
        self,
        gateway: ChannelGatewayContract,
        message: InboundMessage,
    ) -> None:
        try:
            interactions = self.interactions()
            # NOTE: first, or the sweep would still run what the person sends again
            if message.interaction_id is not None and interactions is not None:
                await interactions.give_up(message.interaction_id)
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
                await self.inbox.settle((message,))

    async def _reserve(self, message: InboundMessage) -> bool:
        try:
            return await self.inbox.accept(message)
        except Exception as error:
            # NOTE: dedupe is best-effort; availability beats exactly-once here
            self.logger.warning(
                'Dedupe unavailable; processing without it: %s',
                error,
                exc_info=True,
            )
            return True
