from typing import override

from app.core.providers.command import CommandProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.temporal import ClockProvider
from app.core.settings import HuginnSettings
from lib.command import CommandContract
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityMenuRefreshServiceContract,
    IdentityResolutionServiceContract,
    IdentityTargetServiceContract,
)
from .exceptions import IdentityLinkSecretError
from .management import IdentityManagementService
from .services import PrincipalLinker, PrincipalResolver
from .sources.sqlalchemy import ExternalIdentityRecord, UserRecord
from .tokens import IdentityTokenCodec

__all__ = (
    'ExternalIdentityRecord',
    'IdentityCommandProvider',
    'IdentityProvider',
    'UserRecord',
)


def _token_codec(container: ContainerContract) -> IdentityTokenCodec:
    configured = container.resolve(HuginnSettings).identity_link_secret
    if configured is None:
        raise IdentityLinkSecretError('identity link secret is not configured')
    return IdentityTokenCodec(configured.get_secret_value().encode())


class IdentityProvider(ProviderContract):
    dependencies = (DatabaseProvider, GUIDProvider, ClockProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(IdentityTokenCodec, factory=_token_codec, shared=True)
        container.bind(
            IdentityLinkingServiceContract,
            constructor=PrincipalLinker,
            shared=True,
        )
        container.bind(
            IdentityManagementServiceContract,
            factory=lambda c: IdentityManagementService(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                c.resolve(IdentityTokenCodec),
                c.resolve(IdentityTargetServiceContract),
                menus=lambda: (
                    c.resolve(IdentityMenuRefreshServiceContract)
                    if c.bound(IdentityMenuRefreshServiceContract)
                    else None
                ),
            ),
            shared=True,
        )
        container.bind(
            IdentityResolutionServiceContract,
            constructor=PrincipalResolver,
            shared=True,
        )


class IdentityCommandProvider(ProviderContract):
    dependencies = (CommandProvider, IdentityProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .commands import cli

        container.resolve(CommandContract).mount('identities', cli)
