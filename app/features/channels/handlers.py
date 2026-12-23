from collections.abc import Callable, Iterator

from pydantic import ValidationError

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.notices import Notice, NoticeParam
from app.core.history import resolve_time_zone
from app.core.localization import resolve_locale
from app.features.conversations.contracts import ConversationServiceContract
from app.features.identities.contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.entities import IdentitySettingsPatch, LinkedPrincipal
from app.features.identities.exceptions import IdentitySettingsError
from app.features.interactions.contracts import InteractionServiceContract
from app.features.notices.providers import render_text
from lib.result import Err
from lib.temporal import ClockContract, ClockManager

from .registry import Command, CommandHelp, CommandRegistry

type ControlFactory = Callable[[], ConversationServiceContract]
type LinkerFactory = Callable[[], IdentityLinkingServiceContract]
type RegistryFactory = Callable[[], CommandRegistry]
type ResolverFactory = Callable[[], IdentityResolutionServiceContract]


class CommandHandlers:
    def __init__(
        self,
        identities: ResolverFactory,
        linking: LinkerFactory,
        conversations: ControlFactory,
        registry: RegistryFactory,
        management: Callable[[], IdentityManagementServiceContract] | None = None,
        *,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
        defaults: Callable[[], tuple[str, str]] = lambda: ('en', 'UTC'),
        clock: ClockContract | None = None,
    ) -> None:
        self.interactions = interactions
        self.conversations = conversations
        self.identities = identities
        self.linking = linking
        self.registry = registry
        self.management = management
        self.defaults = defaults
        self.clock = clock or ClockManager()

    def commands(self) -> Iterator[Command]:
        for name, handler in (
            ('cancel', self.cancel),
            ('compact', self.compact),
            ('help', self.help),
            ('new', self.new),
            ('iam', self.iam),
            ('invite', self.invite),
            ('displayname', self.display_name),
            ('identity', self.identity),
            ('register', self.register),
            ('start', self.start),
            ('language', self.language),
            ('timezone', self.timezone),
        ):
            code = 'menu.' + name
            yield Command(
                name,
                render_text(code, {}, 'en'),
                handler,
                description_code=code,
                sensitive=name in ('invite', 'register', 'iam'),
            )

    async def cancel(self, command: InboundCommand, message: InboundMessage) -> Notice:
        return Notice(code='command.nothing_running')

    async def compact(self, command: InboundCommand, message: InboundMessage) -> Notice:
        folded = await self.conversations().compact(
            message.channel,
            message.chat,
            message.thread_key,
        )
        return Notice(code='command.compacted' if folded else 'command.nothing_to_fold')

    async def help(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> CommandHelp:
        return CommandHelp(
            builtins=tuple(
                item.name for item in self.registry().listing() if item.description_code
            ),
            scoped=tuple(
                (item.name, item.description)
                for item in self.registry().listing()
                if not item.description_code
            ),
        )

    async def identity(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        if not message.private:
            return Notice(code='command.private_identity')
        if message.user is None:
            return Notice(code='command.unidentified')
        principal = await self.identities().resolve(
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(principal, LinkedPrincipal):
            return Notice(
                code='command.linked',
                params={'account': str(principal.user_id)},
            )
        return Notice(code='command.anonymous')

    async def new(self, command: InboundCommand, message: InboundMessage) -> Notice:
        if (interactions := self.interactions()) is not None:
            await interactions.cancel(
                message.channel,
                message.chat,
                message.thread_key,
            )
        reset = await self.conversations().reset(
            message.channel,
            message.chat,
            message.thread_key,
        )
        return Notice(code='command.fresh' if reset else 'command.nothing_held')

    async def register(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        if not command.args:
            return Notice(code='command.missing_code')
        return await self._link(command.args, message)

    async def start(self, command: InboundCommand, message: InboundMessage) -> Notice:
        for prefix in ('register_', 'link_'):
            if command.args.startswith(prefix):
                return await self._link(command.args.removeprefix(prefix), message)
        return Notice(code='command.welcome')

    async def _link(self, credential: str, message: InboundMessage) -> Notice:
        if not message.private:
            return Notice(code='command.private_identity')
        if message.user is None:
            return Notice(code='command.unidentified')
        if self.management is not None:
            registered = await self.management().register(
                credential,
                message.kind,
                message.channel,
                message.user,
            )
            if isinstance(registered, Err):
                return Notice(code='command.invalid_invite')
            if registered.value is None:
                return Notice(code='command.invite_accepted')
            return Notice(
                code='command.link_done',
                params={'account': str(registered.value.user_id)},
            )
        linked = await self.linking().link(
            credential,
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(linked, Err):
            return Notice(code='command.invalid_invite')
        return Notice(
            code='command.link_done',
            params={'account': str(linked.value.user_id)},
        )

    async def iam(self, command: InboundCommand, message: InboundMessage) -> Notice:
        if not message.private:
            return Notice(code='command.private_identity')
        if message.user is None:
            return Notice(code='command.unidentified')
        principal = await self.identities().resolve(
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(principal, LinkedPrincipal):
            return Notice(
                code='command.identity_self',
                params={'handle': principal.handle, 'account': str(principal.user_id)},
            )
        if not command.args or self.management is None:
            return Notice(code='command.registration_usage')
        result = await self.management().claim(
            message.kind,
            message.channel,
            message.user,
            command.args,
        )
        if isinstance(result, Err):
            return Notice(
                code='command.invalid_handle'
                if result.error.reason in {'name_conflict', 'handle_mismatch'}
                else 'command.invalid_invite',
            )
        return Notice(code='command.registered', params={'handle': result.value.handle})

    async def invite(self, command: InboundCommand, message: InboundMessage) -> Notice:
        if not message.private:
            return Notice(code='command.private_identity')
        if message.user is None:
            return Notice(code='command.unidentified')
        if not command.args or self.management is None:
            return Notice(code='command.invite_usage')
        try:
            issued = await self.management().invite(
                message.kind,
                message.channel,
                message.user,
                command.args,
            )
        except ValueError:
            return Notice(code='command.invalid_target')
        return Notice(
            code='command.invite_issued',
            params={
                'target': command.args,
                'code': issued.short_code,
                'expires_at': issued.expires_at.isoformat(),
            },
        )

    async def display_name(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        if not message.private:
            return Notice(code='command.private_identity')
        if message.user is None:
            return Notice(code='command.unidentified')
        if self.management is None:
            return Notice(code='command.identity_unavailable')
        try:
            await self.management().display_name(
                message.kind,
                message.channel,
                message.user,
                command.args,
            )
        except IdentitySettingsError as error:
            return Notice(
                code='command.anonymous'
                if error.reason == 'unlinked'
                else 'command.invalid_display_name',
            )
        except ValueError:
            return Notice(code='command.invalid_display_name')
        return Notice(code='command.display_name_updated')

    async def language(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        return await self._setting('language', 'locale', command, message)

    async def timezone(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        return await self._setting('timezone', 'time_zone', command, message)

    async def _setting(
        self,
        name: str,
        key: str,
        command: InboundCommand,
        message: InboundMessage,
    ) -> Notice:
        if command.args and not message.private:
            return Notice(code='command.private_identity')
        principal = (
            await self.identities().resolve(message.kind, message.channel, message.user)
            if message.user
            else None
        )
        linked = principal if isinstance(principal, LinkedPrincipal) else None
        if command.args:
            if message.user is None:
                return Notice(code='command.unidentified')
            if linked is None:
                return Notice(code='command.anonymous')
            if self.management is None:
                return Notice(code='command.identity_unavailable')
            try:
                patch = IdentitySettingsPatch.model_validate(
                    {key: command.args.strip()},
                )
                linked = await self.management().update_settings(
                    message.kind,
                    message.channel,
                    message.user,
                    **patch.model_dump(exclude_unset=True),
                )
            except (ValidationError, IdentitySettingsError) as error:
                if (
                    isinstance(error, IdentitySettingsError)
                    and error.reason == 'unlinked'
                ):
                    return Notice(code='command.anonymous')
                return Notice(code=f'command.{name}_invalid')
        defaults = self.defaults()
        locale = resolve_locale(
            linked.locale if linked else None,
            message.language_code,
            defaults[0],
        )
        zone = resolve_time_zone(linked.time_zone if linked else None, defaults[1]).key
        params = dict[str, NoticeParam](
            {'locale': locale} if key == 'locale' else {'time_zone': zone},
        )
        if command.args:
            if key == 'time_zone':
                params['now'] = self.clock.now().isoformat()
            return Notice(code=f'command.{name}_updated', params=params)
        override = linked is not None and getattr(linked, key) is not None
        return Notice(
            code=f'command.{name}_status' + ('_override' if override else ''),
            params=params,
        )
