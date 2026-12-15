from typing import override

from app.contracts.channels import ChannelNotifierContract
from app.contracts.messages import PushRetentionContract
from app.contracts.runs import RunStreamContract
from app.core.config.registry import HuginnConfig
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.redis import RedisProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import TranscriptServiceContract, TurnServiceContract
from app.features.agents.providers import TurnProvider
from app.features.auth.providers import AuthProvider
from app.features.blobs.config import BLOBS
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.providers import BlobProvider
from app.features.channels.contracts import AttachmentReadingServiceContract
from app.features.channels.providers import ChannelProvider
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.providers import ConversationProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract

from .attachments import AttachmentIntake
from .handlers import ChatHandlers
from .interactions import InteractionHTTP
from .lifecycle import MessageLifecycle
from .push import PushMessages
from .push_store import PushStore
from .replay import ReplayTurns
from .runs import CAPACITY, INDEX, LEASE, RETENTION, RunStream
from .services import ChatService
from .store import RedisReplayStore, ReplayStore


def _handlers(container: ContainerContract) -> ChatHandlers:
    return ChatHandlers(
        container.resolve(ChatService),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(ReplayTurns),
    )


def _service(container: ContainerContract) -> ChatService:
    return ChatService(
        container.resolve(TurnServiceContract),
        container.resolve(RedisContract),
        container.resolve(GUIDContract),
        container.resolve(BlobServiceContract),
        AttachmentIntake(
            container.resolve(BlobServiceContract),
            container.resolve(AttachmentReadingServiceContract),
        ),
        identities=lambda: container.resolve(IdentityResolutionServiceContract),
        uploads=container.resolve(HuginnConfig).section(BLOBS).retention.generated,
        logger=container.resolve(Logger),
    )


class MessageProvider(ProviderContract):
    dependencies = (
        DatabaseProvider,
        AuthProvider,
        IdentityProvider,
        InteractionProvider,
        BlobProvider,
        ChannelProvider,
        ClockProvider,
        ConversationProvider,
        GUIDProvider,
        RedisProvider,
        TurnProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            PushStore,
            factory=lambda c: PushStore(
                lambda: c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
            shared=True,
        )
        container.bind(
            PushRetentionContract,
            factory=lambda c: c.resolve(PushStore),
            shared=True,
        )
        container.bind(
            PushMessages,
            factory=lambda c: PushMessages(
                c.resolve(ChannelNotifierContract),
                c.resolve(ConversationAnchorServiceContract),
                c.resolve(GUIDContract),
                c.resolve(PushStore),
                c.resolve(InteractionServiceContract),
                c.resolve(HuginnConfig),
                transcripts=lambda: c.resolve(TranscriptServiceContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
        container.bind(
            InteractionHTTP,
            factory=lambda c: InteractionHTTP(
                c.resolve(InteractionServiceContract),
                c.resolve(IdentityResolutionServiceContract),
                c.resolve(PushStore),
                c.resolve(HuginnConfig),
                transcripts=lambda: c.resolve(TranscriptServiceContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
        container.bind(
            MessageLifecycle,
            factory=lambda c: MessageLifecycle(
                c.resolve(PushStore),
                c.resolve(ChannelNotifierContract),
                c.resolve(InteractionServiceContract),
            ),
            shared=True,
        )
        container.bind(ChatService, factory=_service, shared=True)
        container.bind(
            ReplayTurns,
            factory=lambda c: ReplayTurns(c.resolve(ReplayStore), c.resolve(Logger)),
            shared=True,
        )
        container.bind(
            ReplayStore,
            factory=lambda c: RedisReplayStore(c.resolve(RedisContract)),
            shared=True,
        )
        container.bind(ChatHandlers, factory=_handlers, shared=True)
        container.bind(
            RunStreamContract,
            factory=lambda c: RunStream(
                RedisReplayStore(
                    c.resolve(RedisContract),
                    capacity=CAPACITY,
                    lease=LEASE,
                    retention=RETENTION,
                    index=INDEX,
                ),
                c.resolve(Logger).bind(component='runs'),
            ),
            shared=True,
        )


class MessageEndpointProvider(ProviderContract):
    dependencies = (MessageProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router
        from .identity import router as identity_router
        from .interaction_endpoints import router as interaction_router

        container.resolve(RouterContract).include(router)
        container.resolve(RouterContract).include(identity_router)
        container.resolve(RouterContract).include(interaction_router)
