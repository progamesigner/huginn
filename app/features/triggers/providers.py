from typing import override

from app.contracts.channels import ChannelNotifierContract
from app.contracts.runs import LocalRunsContract, TurnSource
from app.core.claims import unscripted
from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.redis import RedisProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.providers import AgentProvider
from app.features.channels.providers import ChannelProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.tools.providers import ToolProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract

from .callbacks import CallbackService
from .contracts import CallbackServiceContract
from .services import TriggerTurns


def trigger_source(container: ContainerContract) -> TurnSource:
    turns = TriggerTurns(
        lambda: container.resolve(DatabaseContract),
        lambda: container.resolve(TurnServiceContract),
        lambda: container.resolve(ChannelNotifierContract),
        lambda: container.resolve(LocalRunsContract),
        container.resolve(ClockContract),
        container.resolve(Logger).bind(component='triggers'),
        config=lambda: (
            container.resolve(HuginnConfig) if container.bound(HuginnConfig) else None
        ),
        redis=lambda: (
            container.resolve(RedisContract) if container.bound(RedisContract) else None
        ),
        identities=lambda: (
            container.resolve(IdentityResolutionServiceContract)
            if container.bound(IdentityResolutionServiceContract)
            else None
        ),
    )
    # Database webhooks and outstanding callbacks can arrive without a named trigger.
    return TurnSource('trigger:', lambda: True, turns.answer, unscripted)


class TriggerProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        ChannelProvider,
        ClockProvider,
        ConfigProvider,
        DatabaseProvider,
        GUIDProvider,
        IdentityProvider,
        LoggingProvider,
        RedisProvider,
        ToolProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            CallbackServiceContract,
            factory=lambda c: CallbackService(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
            ),
            shared=True,
        )


class TriggerEndpointProvider(ProviderContract):
    dependencies = (TriggerProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router

        container.resolve(RouterContract).include(router)
