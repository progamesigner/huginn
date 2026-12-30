from typing import override

from app.contracts.channels import ChannelResolverContract, CommandPrivacyContract
from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.http import HTTPClientProvider
from app.features.assets.providers import AssetsProvider
from app.features.conversations.providers import ConversationProvider
from app.features.identities.providers import IdentityProvider
from app.features.workflows.providers import WorkflowsProvider
from lib.container import ContainerContract, ProviderContract
from lib.http import HTTPClientContract
from lib.observability import Logger

from .config import TRANSCRIPTION
from .contracts import AttachmentReadingServiceContract, TranscriptionServiceContract
from .registry import ChannelKind, ChannelRegistry, Command, CommandRegistry
from .repositories import TranscriptionRepository
from .resolver import ChannelSecretResolver
from .services import AttachmentReader, TranscriptionService
from .telegram.rooms import verified_group_agents

__all__ = (
    'ChannelEndpointProvider',
    'ChannelProvider',
    'ChannelRegistryProvider',
    'verified_group_agents',
)


def _reader(container: ContainerContract) -> AttachmentReader:
    return AttachmentReader(
        container.resolve(TranscriptionServiceContract),
        logger=container.resolve(Logger),
    )


def _resolver(container: ContainerContract) -> ChannelSecretResolver:
    return ChannelSecretResolver(container.resolve(HuginnConfig))


def _transcription(container: ContainerContract) -> TranscriptionService:
    return TranscriptionService(
        TranscriptionRepository(
            container.resolve(HTTPClientContract),
            container.resolve(HuginnConfig).section(TRANSCRIPTION),
        ),
    )


class ChannelRegistryProvider(ProviderContract):
    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            ChannelRegistry,
            factory=lambda c: ChannelRegistry(c.collect(ChannelKind)),
            shared=True,
        )
        container.bind(
            CommandRegistry,
            factory=lambda c: CommandRegistry(c.collect(Command)),
            shared=True,
        )
        container.bind(
            CommandPrivacyContract,
            factory=lambda c: c.resolve(CommandRegistry),
            shared=True,
        )


class ChannelProvider(ProviderContract):
    dependencies = (
        AssetsProvider,
        ChannelRegistryProvider,
        ConfigProvider,
        ConversationProvider,
        HTTPClientProvider,
        IdentityProvider,
        WorkflowsProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(ChannelResolverContract, factory=_resolver)
        container.bind(
            TranscriptionServiceContract,
            factory=_transcription,
            shared=True,
        )
        container.bind(
            AttachmentReadingServiceContract,
            factory=_reader,
            shared=True,
        )


class ChannelEndpointProvider(ProviderContract):
    dependencies = (ChannelProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        pass
