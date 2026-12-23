from typing import override

from app.contracts.channels import ChannelCapabilitiesContract, ChannelNotifierContract
from app.contracts.runs import ScheduledTurnContract
from app.contracts.tasks import TaskLifecycleContract
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.temporal import ClockProvider
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import ConversationProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.decision import DecisionContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .approvals import ApprovalService
from .contracts import ApprovalServiceContract, InteractionServiceContract
from .repositories import InteractionRepository
from .services import InteractionService
from .sources.sqlalchemy import InteractionApprovalRecord, InteractionRecord

__all__ = (
    'InteractionApprovalRecord',
    'InteractionProvider',
    'InteractionRecord',
    'InteractionRepository',
)


class InteractionProvider(ProviderContract):
    dependencies = (
        DatabaseProvider,
        GUIDProvider,
        ClockProvider,
        LoggingProvider,
        ConversationProvider,
        IdentityProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            ApprovalService,
            factory=lambda c: ApprovalService(
                c.resolve(DatabaseContract),
                c.resolve(ClockContract),
                c.resolve(GUIDContract),
            ),
        )
        container.bind(
            ApprovalServiceContract,
            factory=lambda c: c.resolve(ApprovalService),
        )
        container.bind(
            InteractionServiceContract,
            factory=lambda c: InteractionService(
                lambda: c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                lambda: (
                    c.resolve(ChannelNotifierContract)
                    if c.bound(ChannelNotifierContract)
                    else None
                ),
                turns=lambda: (
                    c.resolve(ScheduledTurnContract)
                    if c.bound(ScheduledTurnContract)
                    else None
                ),
                anchors=c.resolve(InteractionAnchorServiceContract),
                decisions=lambda: c.resolve(DecisionContract),
                identities=lambda: c.resolve(IdentityResolutionServiceContract),
                inline=lambda channel: (
                    c.bound(ChannelCapabilitiesContract)
                    and c.resolve(ChannelCapabilitiesContract)
                    .capabilities(channel)
                    .inline_buttons
                ),
                logger=c.resolve(Logger),
                tasks=lambda: c.resolve(TaskLifecycleContract),
            ),
            shared=True,
        )
