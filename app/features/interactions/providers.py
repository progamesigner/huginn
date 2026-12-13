from typing import override

from app.contracts.channels import ChannelNotifierContract
from app.contracts.runs import ScheduledTurnContract
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.temporal import ClockProvider
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import ConversationProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import InteractionServiceContract
from .services import InteractionService
from .sources.sqlalchemy import InteractionApprovalRecord, InteractionRecord

__all__ = ('InteractionApprovalRecord', 'InteractionProvider', 'InteractionRecord')


class InteractionProvider(ProviderContract):
    dependencies = (
        DatabaseProvider,
        GUIDProvider,
        ClockProvider,
        LoggingProvider,
        ConversationProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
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
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
