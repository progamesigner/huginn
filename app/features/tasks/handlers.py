import re
from collections.abc import Awaitable, Callable

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.notices import Notice
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal

from .contracts import TaskServiceContract
from .entities import DIGEST_TIME
from .notices import digest_notice, overview_notice


def waiting_handler(
    tasks: Callable[[], TaskServiceContract],
) -> Callable[[InboundCommand, InboundMessage], Awaitable[Notice]]:
    async def waiting(command: InboundCommand, message: InboundMessage) -> Notice:
        service, chat = tasks(), (message.channel, message.chat)
        return overview_notice(
            await service.waiting(*chat),
            await service.page(*chat, statuses=('active',), limit=100),
        )

    return waiting


def digest_handler(
    tasks: Callable[[], TaskServiceContract],
    identities: Callable[[], IdentityResolutionServiceContract],
) -> Callable[[InboundCommand, InboundMessage], Awaitable[Notice]]:
    async def digest(command: InboundCommand, message: InboundMessage) -> Notice:
        wanted = command.args.strip().lower()
        if wanted and not message.private:
            return Notice(code='command.private_identity')
        principal = (
            await identities().resolve(message.kind, message.channel, message.user)
            if message.user
            else None
        )
        account = principal.user_id if isinstance(principal, LinkedPrincipal) else None
        if not wanted:
            return digest_notice(await tasks().digest(account))
        if account is None:
            return Notice(
                code='command.anonymous' if message.user else 'command.unidentified',
            )
        at = None if wanted == 'off' else wanted.zfill(5)
        if at is not None and not re.fullmatch(DIGEST_TIME, at):
            return Notice(code='command.digest_invalid')
        return digest_notice(await tasks().set_digest(account, at))

    return digest
