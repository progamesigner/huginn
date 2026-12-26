from typing import override

from app.contracts.channels import ChannelCapabilitiesContract
from app.contracts.tasks import TaskLifecycleContract, WorkControlContract
from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.channels.providers import ChannelProvider
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import ConversationProvider, OutboxService
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.interactions.providers import InteractionProvider
from app.features.runs.contracts import RunServiceContract
from app.features.runs.providers import RunProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.router import RouterContract
from lib.temporal import ClockContract

from .contracts import TaskServiceContract
from .services import TaskService


def _service(container: ContainerContract) -> TaskService:
    return TaskService(
        container.resolve(DatabaseContract),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(HuginnConfig),
        container.resolve(InteractionAnchorServiceContract),
        container.resolve(IdentityResolutionServiceContract),
        lambda: container.resolve(RunServiceContract),
        lambda: (
            container.resolve(ChannelCapabilitiesContract)
            if container.bound(ChannelCapabilitiesContract)
            else None
        ),
        container.resolve(Logger).bind(component='tasks'),
        container.resolve(OutboxService),
    )


class TaskProvider(ProviderContract):
    dependencies = (
        ChannelProvider,
        ClockProvider,
        ConfigProvider,
        ConversationProvider,
        DatabaseProvider,
        GUIDProvider,
        IdentityProvider,
        InteractionProvider,
        LoggingProvider,
        RunProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(TaskServiceContract, factory=_service, shared=True)
        container.bind(
            TaskLifecycleContract,
            factory=lambda c: c.resolve(TaskServiceContract),
        )
        container.bind(
            WorkControlContract,
            factory=lambda c: c.resolve(TaskServiceContract),
        )


class TaskEndpointProvider(ProviderContract):
    dependencies = (TaskProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router

        container.resolve(RouterContract).include(router)


__all__ = ('TaskEndpointProvider', 'TaskProvider')
