import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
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
from app.core.exceptions import AppError, InternalServerError
from app.core.history import resolve_time_zone
from app.core.localization import config_localization_defaults, resolve_locale
from app.features.agents.config import DEFAULTS
from app.features.channels.config import CHANNELS, ChannelConfig
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal, Principal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.notices.providers import render_text
from lib.concurrency import TaskSupervisorContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.temporal import ClockContract, Timer

from .actor import TelegramChatActor
from .config import TelegramChannelConfig, shared_channels
from .inbox import TelegramInbox
from .menus import TelegramMenuService
from .rooms import TelegramRooms, group_message_id
from .turns import addresses_all


def route_group(
    channels: Mapping[str, ChannelConfig],
    message: InboundMessage,
) -> InboundMessage | None:
    if message.private:
        return message
    peers = (
        {
            name: bot
            for name in message.room_channels
            if isinstance(bot := channels.get(name), TelegramChannelConfig)
        }
        if message.room_channels
        else shared_channels(channels, message.chat)
    )
    if message.channel not in peers:
        return message
    primary = next(iter(peers))
    names = {(bot.bot_username or '').lower(): key for key, bot in peers.items()}
    target = None
    if message.callback_query_id is not None:
        target = message.channel
    elif command := re.match(r'^/\w+@(\w+)', message.text):
        target = names.get(command[1].lower())
        if target is None:
            return None
    elif not addresses_all(message):
        for mention in re.finditer(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)', message.text):
            if (target := names.get(mention[1].lower())) is not None:
                break
            if mention[1].lower().endswith('bot'):
                return None
            if message.room_channels and any(
                isinstance(other, TelegramChannelConfig)
                and (other.bot_username or '').lower() == mention[1].lower()
                for other in channels.values()
            ):
                return None
        if target is None and message.reply_bot:
            target = names.get(message.reply_bot.lower())
            if target is None:
                return None
    # Only the addressed bot can download files referenced by its webhook.
    if (target or primary) != message.channel:
        return None
    reply_channel = message.channel
    if message.supergroup and message.reply_bot:
        reply_channel = names.get(message.reply_bot.lower(), message.channel)
    return message.model_copy(
        update={
            'channel': primary,
            'bot_channel': message.channel,
            'id': group_message_id(primary, message.channel, message.id),
            'reply_to': group_message_id(primary, reply_channel, message.reply_to)
            if message.reply_to
            else None,
            'addressed': target is not None,
        },
    )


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
        rooms: Callable[[], TelegramRooms] | None = None,
        menus: TelegramMenuService | None = None,
        identities: Callable[[], IdentityResolutionServiceContract | None] = lambda: (
            None
        ),
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
        accepting: Callable[[], AbstractContextManager[None]] = nullcontext,
    ) -> None:
        self.accepting = accepting
        self.rooms = rooms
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
    async def handle(self, message: InboundMessage) -> bool | None:
        # NOTE: the clock starts here, before dedupe, so the measured acknowledgement
        # covers everything this service does rather than only the vendor call
        try:
            with bound_contextvars(turn_id=uuid4().hex):
                return await self._accept(message)
        except Exception as failure:
            self.logger.exception(
                'Telegram acceptance failed',
                exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
            )
            raise InternalServerError('Message could not be accepted') from None

    async def _room(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> InboundMessage | bool | None:
        if (
            not self.rooms
            or not message.user
            or not message.user.isdecimal()
            or not message.chat.startswith('-')
        ):
            return None
        user = int(message.user)
        rooms = self.rooms()
        limits = self.config.section(DEFAULTS).discussion
        command = re.fullmatch(
            r'/(join|leave|verify)@(\w+)',
            message.text.strip(),
            re.IGNORECASE,
        )
        if command:
            if (
                message.callback_query_id
                or not message.command
                or command[2].lower() != (channel.bot_username or '').lower()
            ):
                return None
            action = command[1].lower()
            if not channel.allows_group_user(user) or (
                action != 'verify' and user != channel.group_owner
            ):
                return False
            return await rooms.apply(
                chat=message.chat,
                channel=message.channel,
                user=message.user,
                event=int(message.id),
                action=action,
                max_agents=limits.max_agents,
            )
        if not channel.allows_group_user(user):
            return None
        roster = await rooms.roster(message.chat, message.user)
        if message.channel not in roster or not limits.allows_agents(len(roster)):
            return None
        for name, verified in roster.items():
            peer = self._channel(name)
            if not verified or not peer or not peer.allows_group_user(user):
                return None
        return message.model_copy(update={'room_channels': tuple(roster)})

    async def _accept(self, message: InboundMessage) -> bool | None:
        timer = self.clock.timer()
        channel = self._channel(message.channel)
        if channel is None:
            self.logger.error('No telegram channel named %s', message.channel)
            return

        if channel.group_owner is not None and not message.private:
            admitted = await self._room(channel, message)
            if not isinstance(admitted, InboundMessage):
                return admitted
            message = admitted

        if channel.shared_groups or message.room_channels:
            routed = route_group(self.config.section(CHANNELS).root, message)
            if routed is None:
                return
            message = routed

        if self.menus is not None:
            self.menus.schedule(channel, message)

        if message.callback_query_id is not None and message.interaction_id is None:
            await self._acknowledge(self.gateway(channel), message, timer)

        if await self.inbox.duplicate(message):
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

        with self.accepting():
            if message.interaction_id is not None:
                await self._interaction_press(channel, message)
            else:
                await self.actor.handle(channel, message)
            await self.inbox.settle((message,))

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
            if (
                principal is None
                and identities
                and message.user
                and message.bot_channel is None
            ):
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
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> None:
        gateway = self.gateway(channel)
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
                if message.user is not None and message.bot_channel is None
                else None
            )
            account = (
                principal.user_id if isinstance(principal, LinkedPrincipal) else None
            )
            if (
                identities
                and message.user
                and message.language_code
                and message.bot_channel is None
            ):
                await identities.observe_language(
                    message.kind,
                    message.channel,
                    message.user,
                    message.language_code,
                )
            fallback = channel.agent or (
                channel.router.fallback if channel.router else None
            )
            await service.resolve(
                message.interaction_id,
                account,
                ResponseInput(index=message.interaction_choice_index),
                channel=message.channel,
                chat=message.chat,
                via='button',
                inbound=(message, fallback or ''),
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
            return
        await self._answer_press(
            gateway,
            message,
            Notice(code='callback.answered'),
            False,
            principal,
        )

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
