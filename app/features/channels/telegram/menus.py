import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ChannelGatewayFactoryContract,
    ChannelMenuContract,
    InboundMessage,
)
from app.core.config.registry import HuginnConfig
from app.core.localization import config_localization_defaults, resolve_locale
from app.features.agents.contracts import ScopedCommandsServiceContract
from app.features.agents.entities import TurnPrompt, TurnRequest
from app.features.channels.config import CHANNELS, routing_policy
from app.features.channels.registry import CommandRegistry
from app.features.identities.contracts import (
    IdentityMenuRefreshServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.entities import LinkedPrincipal
from lib.concurrency import TaskSupervisor
from lib.observability import Logger

from .config import TelegramChannelConfig

_NAME = re.compile(r'^[a-z0-9_]{1,32}$')
_SYNC_TIMEOUT = 30.0
_DRAIN_GRACE = timedelta(seconds=5)

type MenuKey = tuple[str, str, str | None]


class TelegramMenuService(IdentityMenuRefreshServiceContract):
    def __init__(
        self,
        commands: ScopedCommandsServiceContract | None,
        builtins: CommandRegistry,
        identities: IdentityResolutionServiceContract
        | Callable[[], IdentityResolutionServiceContract],
        gateways: ChannelGatewayFactoryContract,
        *,
        logger: Logger,
        config: HuginnConfig | None = None,
    ) -> None:
        self.commands = commands
        self.config = config
        self.builtins = builtins
        self._identities = identities
        self.gateways = gateways
        self.logger = logger.bind(component='telegram-menu')
        self.locks = dict[MenuKey, tuple[asyncio.Lock, int]]()
        self.fingerprints = OrderedDict[MenuKey, str]()
        self.tasks = TaskSupervisor(logger=self.logger, grace=_DRAIN_GRACE)
        self.pending = dict[
            MenuKey,
            tuple[TelegramChannelConfig, InboundMessage, ChannelMenuContract],
        ]()
        self.backoff = 0.5

    @property
    def identities(self) -> IdentityResolutionServiceContract:
        if isinstance(self._identities, IdentityResolutionServiceContract):
            return self._identities
        return self._identities()

    def schedule(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> None:
        # A menu is a convenience: it never delays or fails the conversation.
        target = self._target(channel, message)
        if target is None:
            return
        gateway, key = target
        queued = key in self.pending
        self.pending[key] = (channel, message, gateway)
        if not queued:
            self.tasks.spawn(self._bounded(key))

    @override
    async def refresh_account(self, account: UUID) -> None:
        if self.config is None or CHANNELS.key not in self.config.sections:
            return
        configured = self.config.section(CHANNELS).root
        for link in await self.identities.list_external(account):
            channel = configured.get(link.realm)
            if link.provider != 'telegram' or not isinstance(
                channel,
                TelegramChannelConfig,
            ):
                continue
            if not link.external_user_id.isdecimal() or int(link.external_user_id) <= 0:
                continue
            language = link.profile.get('language_code')
            self.schedule(
                channel,
                InboundMessage(
                    channel=link.realm,
                    chat=link.external_user_id,
                    user=link.external_user_id,
                    kind='telegram',
                    event='menu-refresh',
                    id='menu-refresh',
                    text='',
                    private=True,
                    language_code=language if isinstance(language, str) else None,
                ),
            )

    async def dispose(self) -> None:
        await self.tasks.dispose()
        self.pending.clear()

    async def drain(self) -> None:
        await self.tasks.drain()

    def _target(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> tuple[ChannelMenuContract, MenuKey] | None:
        if message.user is None or message.bot_channel is not None:
            return None
        gateway = self.gateways.gateway(channel.token)
        if not isinstance(gateway, ChannelMenuContract):
            return None
        member = None if message.private else message.user
        bot = hashlib.sha256(channel.token.get_secret_value().encode()).hexdigest()
        return gateway, (bot, message.chat, member)

    async def _bounded(self, key: MenuKey) -> None:
        async with self._serial(key):
            latest = self.pending.pop(key, None)
            if latest is None:
                return
            channel, message, gateway = latest
            try:
                async with asyncio.timeout(_SYNC_TIMEOUT):
                    await self._publish(channel, message, gateway, key)
            except TimeoutError:
                self.fingerprints.pop(key, None)
                self.logger.warning(
                    'Menu synchronization timed out channel=%s',
                    message.channel,
                )
            except Exception:
                self.logger.exception(
                    'Menu synchronization failed channel=%s',
                    message.channel,
                )

    @asynccontextmanager
    async def _serial(self, key: MenuKey) -> AsyncGenerator[None]:
        lock, users = self.locks.get(key, (asyncio.Lock(), 0))
        self.locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self.locks[key]
            if users == 1:
                del self.locks[key]
            else:
                self.locks[key] = (lock, users - 1)

    async def synchronize(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> None:
        target = self._target(channel, message)
        if target is None:
            return
        gateway, key = target
        async with self._serial(key):
            await self._publish(channel, message, gateway, key)

    async def _publish(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
        gateway: ChannelMenuContract,
        key: MenuKey,
    ) -> None:
        # Runs inside the per-menu serial section and resolves identity there:
        # a queued old calculation never overwrites the menu computed after a
        # link or an unlink.
        user = message.user
        if user is None:
            return
        member = key[2]
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(self.backoff * 2 ** (attempt - 1))
            publishing = False
            try:
                principal = await self.identities.resolve(
                    message.kind,
                    message.channel,
                    user,
                )
                linked = principal if isinstance(principal, LinkedPrincipal) else None
                prompt = TurnPrompt(
                    text='',
                    actor=principal.stable_key,
                    account=str(linked.user_id) if linked else None,
                    handle=linked.handle if linked else None,
                    memory_scope=linked.memory_scope if linked else None,
                )
                request = TurnRequest(
                    channel=message.channel,
                    chat=message.chat,
                    policy=routing_policy(channel),
                    prompts=(prompt,),
                )
                scoped = (
                    await self.commands.inventory(request)
                    if self.commands is not None
                    and self.commands.enabled(request.policy)
                    else ()
                )
                defaults = (
                    config_localization_defaults(self.config)
                    if self.config
                    else ('en', 'UTC')
                )
                locale = resolve_locale(
                    linked.locale if linked else None,
                    message.language_code,
                    defaults[0],
                )
                listing = [
                    (item.name, item.describe(locale))
                    for item in self.builtins.listing()
                ] + [(item.name, item.description) for item in scoped]
                publishable = []
                for name, description in listing:
                    if not _NAME.fullmatch(name) or not 1 <= len(description) <= 256:
                        self.logger.warning(
                            'Command /%s cannot appear in the Telegram menu; use /help',
                            name,
                        )
                        continue
                    publishable.append((name, description))
                if len(publishable) > 100:
                    self.logger.warning(
                        'Telegram menu capacity exceeded; use /help for the complete list',
                    )
                menu = tuple(publishable[:100])
                fingerprint = hashlib.sha256(
                    json.dumps(
                        (prompt.account, prompt.memory_scope, locale, menu),
                    ).encode(),
                ).hexdigest()
                if self.fingerprints.get(key) == fingerprint:
                    self.fingerprints.move_to_end(key)
                    return
                # Setting replaces the scope's menu; a failure falls through to
                # removing obsolete entries. A menu is never an authorization cache.
                publishing = True
                await gateway.set_commands(message.chat, member, menu)
                self.fingerprints[key] = fingerprint
                self.fingerprints.move_to_end(key)
                while len(self.fingerprints) > 256:
                    self.fingerprints.popitem(last=False)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                self.fingerprints.pop(key, None)
                self.logger.warning(
                    'Menu synchronization failed attempt=%d channel=%s',
                    attempt + 1,
                    message.channel,
                    exc_info=True,
                )
                # Only a failed replacement leaves the menu in an unknown state;
                # a failed lookup keeps the published menu until the next try.
                if not publishing:
                    continue
                try:
                    await gateway.delete_commands(message.chat, member)
                except Exception:
                    self.logger.warning(
                        'Could not remove the obsolete menu channel=%s',
                        message.channel,
                        exc_info=True,
                    )
