from typing import override

from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.llm import LLMProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import TranscriptServiceContract
from app.features.agents.providers import AgentProvider
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.providers import BlobProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.llm import LLMContract
from lib.observability import Logger
from lib.router import RouterContract
from lib.temporal import ClockContract

from .contracts import (
    ConversationAnchorServiceContract,
    ConversationServiceContract,
    InteractionAnchorServiceContract,
)
from .interaction_anchors import InteractionAnchorService
from .services import (
    ConversationAnchorService,
    ConversationControl,
    ConversationTranscriptStore,
)


def _control(container: ContainerContract) -> ConversationControl:
    return ConversationControl(
        container.resolve(DatabaseContract),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(LLMContract),
        container.resolve(HuginnConfig),
        logger=container.resolve(Logger),
    )


def _store(container: ContainerContract) -> ConversationTranscriptStore:
    return ConversationTranscriptStore(
        container.resolve(DatabaseContract),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(LLMContract),
        container.resolve(HuginnConfig),
        container.resolve(BlobServiceContract),
        logger=container.resolve(Logger),
    )


class ConversationProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        BlobProvider,
        ClockProvider,
        ConfigProvider,
        DatabaseProvider,
        GUIDProvider,
        LLMProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            InteractionAnchorServiceContract,
            factory=lambda c: InteractionAnchorService(
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
            shared=True,
        )
        container.bind(
            ConversationServiceContract,
            factory=_control,
            shared=True,
        )
        container.bind(
            ConversationAnchorServiceContract,
            factory=lambda c: ConversationAnchorService(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
            shared=True,
        )
        container.bind(TranscriptServiceContract, factory=_store, shared=True)


class ConversationEndpointProvider(ProviderContract):
    dependencies = (ConversationProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router

        container.resolve(RouterContract).include(router)
