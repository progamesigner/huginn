from typing import override

from app.contracts.channels import ChannelNotifierContract
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.providers import AgentProvider
from app.features.channels.providers import ChannelProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.observability import Logger
from lib.router import RouterContract
from lib.temporal import ClockContract

from .config import TRIGGERS
from .services import TriggerWorker


def _enabled(container: ContainerContract) -> bool:
    try:
        return bool(container.resolve(HuginnConfig).section(TRIGGERS).root)
    except ConfigError:
        return False


def _worker(container: ContainerContract) -> TriggerWorker:
    return TriggerWorker(
        lambda: _enabled(container),
        lambda: container.resolve(DatabaseContract),
        lambda: container.resolve(TurnServiceContract),
        lambda: container.resolve(ChannelNotifierContract),
        container.resolve(ClockContract),
        container.resolve(Logger).bind(component='triggers'),
    )


class TriggerProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        ChannelProvider,
        ClockProvider,
        ConfigProvider,
        DatabaseProvider,
        GUIDProvider,
        LoggingProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(TriggerWorker, factory=_worker, shared=True, eager=True)


class TriggerEndpointProvider(ProviderContract):
    dependencies = (TriggerProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router

        container.resolve(RouterContract).include(router)
