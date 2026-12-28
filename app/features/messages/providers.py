from typing import override

from app.contracts.channels import (
    CommandPrivacyContract,
    DeliveryReceiptContract,
)
from app.contracts.messages import PushRetentionContract
from app.contracts.runs import (
    LocalRunsContract,
    QueuedTurn,
    RunStreamContract,
    TurnSource,
)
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
from app.features.conversations.contracts import (
    InteractionAnchorServiceContract,
)
from app.features.conversations.providers import ConversationProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionProvider
from app.features.runs.providers import RunProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract

from .attachments import AttachmentIntake
from .blobs import BlobHTTP
from .events import EventHTTP
from .http_turns import HTTPOutcomes, fixed_route
from .interactions import InteractionHTTP
from .push_store import PushStore
from .receipts import MessageReceipts
from .runs import CAPACITY, INDEX, LEASE, RETENTION, RunStream
from .store import RedisReplayStore


def http_source(container: ContainerContract) -> TurnSource:
    async def answer(turn: QueuedTurn) -> None:
        await container.resolve(EventHTTP).answer(turn)

    return TurnSource('http:', lambda: container.bound(EventHTTP), answer, fixed_route)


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
        RunProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            BlobHTTP,
            factory=lambda c: BlobHTTP(
                c.resolve(BlobServiceContract),
                c.resolve(HuginnConfig).section(BLOBS).retention.generated,
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
        container.bind(
            EventHTTP,
            factory=lambda c: EventHTTP(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                c.resolve(HuginnConfig),
                c.resolve(IdentityResolutionServiceContract),
                c.resolve(InteractionAnchorServiceContract),
                AttachmentIntake(
                    c.resolve(BlobServiceContract),
                    c.resolve(AttachmentReadingServiceContract),
                ),
                c.resolve(BlobServiceContract),
                c.resolve(RedisContract),
                c.resolve(TurnServiceContract),
                c.resolve(TranscriptServiceContract),
                c.resolve(LocalRunsContract),
                c.resolve(RunStreamContract),
                c.resolve(CommandPrivacyContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
        container.bind(
            HTTPOutcomes,
            factory=lambda c: HTTPOutcomes(
                lambda: c.resolve(DatabaseContract),
                lambda: c.resolve(RunStreamContract),
                c.resolve(Logger),
            ),
            shared=True,
            eager=True,
        )
        container.bind(
            DeliveryReceiptContract,
            factory=lambda c: MessageReceipts(c.resolve(GUIDContract)),
            shared=True,
        )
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
            InteractionHTTP,
            factory=lambda c: InteractionHTTP(
                c.resolve(InteractionServiceContract),
                c.resolve(IdentityResolutionServiceContract),
                c.resolve(PushStore),
                c.resolve(HuginnConfig),
            ),
            shared=True,
        )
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
                c.resolve(HTTPOutcomes).recover,
            ),
            shared=True,
        )


class MessageEndpointProvider(ProviderContract):
    dependencies = (MessageProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .conversation_endpoints import router as conversation_router
        from .endpoints import router
        from .event_endpoints import router as event_router
        from .identity import router as identity_router
        from .interaction_endpoints import router as interaction_router

        container.resolve(RouterContract).include(router)
        container.resolve(RouterContract).include(event_router)
        container.resolve(RouterContract).include(conversation_router)
        container.resolve(RouterContract).include(identity_router)
        container.resolve(RouterContract).include(interaction_router)
