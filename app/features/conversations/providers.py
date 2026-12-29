from typing import override

from app.contracts.channels import CommandPrivacyContract
from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.llm import LLMProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import TranscriptServiceContract
from app.features.agents.providers import AgentProvider
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.providers import BlobProvider
from app.features.identities.providers import IdentityProvider
from app.features.notices.providers import NoticesProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.llm import LLMContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import (
    ConversationAnchorServiceContract,
    ConversationServiceContract,
    InteractionAnchorServiceContract,
)
from .delivery import Delivery, DeliveryError, DeliveryPlan
from .delivery_worker import DeliveryWorker, failure_diagnostic
from .events import Event, EventDraft
from .interaction_anchors import InteractionAnchorService
from .outbox import OutboxService
from .rendering import RenderContext, ResumeIdentity, render_events
from .repositories import ConversationRepository
from .repositories.anchors import AnchorRepository
from .repositories.bindings import bind_conversation, lock_chats, try_lock_conversation
from .repositories.claims import check_claim, enclosing_held
from .repositories.delivery import DeliveryRepository
from .repositories.events import EventRepository
from .repositories.ownership import EventOwnershipRepository, OwnedMessage
from .repositories.sessions import EventSessionRepository, ResumedSession
from .services import (
    ConversationAnchorService,
    ConversationControl,
    ConversationTranscriptStore,
)
from .sources.sqlalchemy import (
    ConversationRecord,
    EventBlobRecord,
    EventConversationRecord,
    EventRecord,
    HTTPGroupMemberRecord,
)

__all__ = (
    'AnchorRepository',
    'ConversationProvider',
    'ConversationRecord',
    'ConversationRepository',
    'Delivery',
    'DeliveryError',
    'DeliveryPlan',
    'DeliveryRepository',
    'DeliveryWorker',
    'Event',
    'EventBlobRecord',
    'EventConversationRecord',
    'EventDraft',
    'EventOwnershipRepository',
    'EventRecord',
    'EventRepository',
    'EventSessionRepository',
    'HTTPGroupMemberRecord',
    'OutboxService',
    'OwnedMessage',
    'RenderContext',
    'ResumeIdentity',
    'ResumedSession',
    'bind_conversation',
    'check_claim',
    'enclosing_held',
    'failure_diagnostic',
    'lock_chats',
    'render_events',
    'try_lock_conversation',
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
        IdentityProvider,
        NoticesProvider,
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
        container.bind(
            OutboxService,
            factory=lambda c: OutboxService(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                privacy=lambda: (
                    c.resolve(CommandPrivacyContract)
                    if c.bound(CommandPrivacyContract)
                    else None
                ),
            ),
            shared=True,
        )
