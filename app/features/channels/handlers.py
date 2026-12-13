from collections.abc import Callable, Iterator

from app.contracts.channels import InboundCommand, InboundMessage
from app.features.conversations.contracts import ConversationServiceContract
from app.features.identities.contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.entities import AnonymousPrincipal, LinkedPrincipal
from app.features.interactions.contracts import InteractionServiceContract
from lib.result import Err

from .registry import Command, CommandRegistry

type ControlFactory = Callable[[], ConversationServiceContract]
type LinkerFactory = Callable[[], IdentityLinkingServiceContract]
type RegistryFactory = Callable[[], CommandRegistry]
type ResolverFactory = Callable[[], IdentityResolutionServiceContract]

_LINK_PREFIX = 'link_'

_CANCEL = 'Stop the work going on here; add a run id to stop only that run.'
_COMPACT = 'Summarise this chat now to free up context.'
_HELP = 'List the commands I understand.'
_IDENTITY = 'Show which account this chat is linked to.'
_NEW = 'Start over: forget what we have said so far.'
_REGISTER = 'Link this chat to your account with a one-time code.'
_START = 'Say hello and explain how to get started.'

_ANONYMOUS = (
    'This chat is not linked to an account yet.'
    ' Send /register with the code you were given.'
)
_COMPACTED = 'Summarised. I kept the gist and dropped the detail.'
_FRESH = 'Starting over. I have forgotten what we said before this.'
_MISSING_CODE = 'Send the code along with it, like /register ABCD-EFGH-1234.'
_NOTHING_HELD = 'There is nothing here for me to forget yet.'
_NOTHING_TO_FOLD = 'There is nothing worth summarising yet.'
_UNIDENTIFIED = 'Telegram did not tell me who sent that, so I cannot link this chat.'
_WELCOME = (
    'Hello. Send me a message and I will answer.'
    ' Use /help to see what else I understand.'
)


class CommandHandlers:
    conversations: ControlFactory
    identities: ResolverFactory
    linking: LinkerFactory
    registry: RegistryFactory

    def __init__(
        self,
        identities: ResolverFactory,
        linking: LinkerFactory,
        conversations: ControlFactory,
        registry: RegistryFactory,
        management: Callable[[], IdentityManagementServiceContract] | None = None,
        *,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
    ) -> None:
        self.interactions = interactions
        self.conversations = conversations
        self.identities = identities
        self.linking = linking
        self.registry = registry
        self.management = management

    def commands(self) -> Iterator[Command]:
        yield Command('cancel', _CANCEL, self.cancel)
        yield Command('compact', _COMPACT, self.compact)
        yield Command('help', _HELP, self.help)
        yield Command('new', _NEW, self.new)
        yield Command('iam', 'Claim your invited handle.', self.iam)
        yield Command('invite', 'Link your account to another channel.', self.invite)
        yield Command('displayname', 'Update your display name.', self.display_name)
        yield Command('identity', _IDENTITY, self.identity)
        yield Command('register', _REGISTER, self.register)
        yield Command('start', _START, self.start)

    async def cancel(self, command: InboundCommand, message: InboundMessage) -> str:
        # NOTE: a channel with runs stops them before commands are read; this one has none
        return 'Nothing is running here.'

    async def compact(self, command: InboundCommand, message: InboundMessage) -> str:
        folded = await self.conversations().compact(message.channel, message.chat)

        return _COMPACTED if folded else _NOTHING_TO_FOLD

    async def help(self, command: InboundCommand, message: InboundMessage) -> str:
        lines = (
            f'/{registered.name} — {registered.description}'
            for registered in self.registry().listing()
        )

        return '\n'.join(('Here is what I understand:', *lines))

    async def identity(self, command: InboundCommand, message: InboundMessage) -> str:
        if not message.private:
            return 'Manage your identity in a private chat.'
        if message.user is None:
            return _UNIDENTIFIED

        principal = await self.identities().resolve(
            message.kind,
            message.channel,
            message.user,
        )
        match principal:
            case LinkedPrincipal(user_id=user_id):
                return f'This chat is linked to account {user_id}.'
            case AnonymousPrincipal():
                return _ANONYMOUS

    async def new(self, command: InboundCommand, message: InboundMessage) -> str:
        if (interactions := self.interactions()) is not None:
            await interactions.cancel(message.channel, message.chat)
        reset = await self.conversations().reset(message.channel, message.chat)

        return _FRESH if reset else _NOTHING_HELD

    async def register(self, command: InboundCommand, message: InboundMessage) -> str:
        if not command.args:
            return _MISSING_CODE

        return await self._link(command.args, message)

    async def start(self, command: InboundCommand, message: InboundMessage) -> str:
        if command.args.startswith('register_'):
            return await self._link(command.args.removeprefix('register_'), message)
        if command.args.startswith(_LINK_PREFIX):
            return await self._link(command.args.removeprefix(_LINK_PREFIX), message)

        return _WELCOME

    async def _link(self, credential: str, message: InboundMessage) -> str:
        if not message.private:
            return 'Manage your identity in a private chat.'
        if message.user is None:
            return _UNIDENTIFIED

        if self.management is not None:
            registered = await self.management().register(
                credential,
                message.kind,
                message.channel,
                message.user,
            )
            if isinstance(registered, Err):
                return str(registered.error)
            if registered.value is None:
                return 'Invite accepted. Send /iam <handle> to finish registration.'
            return f'Done. This chat is linked to account {registered.value.user_id}.'

        linked = await self.linking().link(
            credential,
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(linked, Err):
            return str(linked.error)

        return f'Done. This chat is linked to account {linked.value.user_id}.'

    async def iam(self, command: InboundCommand, message: InboundMessage) -> str:
        if not message.private:
            return 'Manage your identity in a private chat.'
        if message.user is None:
            return _UNIDENTIFIED
        principal = await self.identities().resolve(
            message.kind,
            message.channel,
            message.user,
        )
        if isinstance(principal, LinkedPrincipal):
            return f'You are {principal.handle} ({principal.user_id}).'
        if not command.args or self.management is None:
            return 'Send /register <code>, then /iam <handle>.'
        result = await self.management().claim(
            message.kind,
            message.channel,
            message.user,
            command.args,
        )
        if isinstance(result, Err):
            return str(result.error)
        return f'Registered as {result.value.handle}.'

    async def invite(self, command: InboundCommand, message: InboundMessage) -> str:
        if not message.private:
            return 'Manage your identity in a private chat.'
        if message.user is None:
            return _UNIDENTIFIED
        if not command.args or self.management is None:
            return 'Send /invite <channel name or http:application>.'
        try:
            issued = await self.management().invite(
                message.kind,
                message.channel,
                message.user,
                command.args,
            )
        except ValueError as error:
            return str(error)
        return f'On {command.args}, send /register {issued.short_code}. Expires at {issued.expires_at.isoformat()}.'

    async def display_name(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> str:
        if not message.private:
            return 'Manage your identity in a private chat.'
        if message.user is None:
            return _UNIDENTIFIED
        if self.management is None:
            return 'Identity management is unavailable.'
        try:
            await self.management().display_name(
                message.kind,
                message.channel,
                message.user,
                command.args,
            )
        except ValueError as error:
            return str(error)
        return 'Display name updated.'
