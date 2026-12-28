from typing import override

from starlette.routing import Route

from app.contracts.channels import ChannelNotifierContract
from app.contracts.messages import PushRetentionContract
from app.contracts.runs import (
    ClaimGateContract,
    LocalRunsContract,
    RunControlContract,
    RunDeliveryContract,
    RunStreamContract,
    ScheduledTurnContract,
    TurnDelegateContract,
    TurnSource,
    WorkerToolsContract,
)
from app.contracts.tasks import TaskLifecycleContract
from app.core.config.registry import HuginnConfig
from app.core.providers.command import CommandProvider
from app.core.providers.config import ConfigProvider
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.redis import RedisProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.features.blobs.config import BLOBS
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.providers import BlobProvider
from app.features.channels.providers import ChannelProvider
from app.features.conversations.contracts import (
    ConversationAnchorServiceContract,
    ConversationServiceContract,
)
from app.features.conversations.providers import ConversationProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionProvider
from lib.command import CommandContract
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import Router, RouterContract
from lib.temporal import ClockContract

from .background import TurnWorker
from .chats import ChatRuns
from .contracts import RunServiceContract, ScheduleServiceContract
from .cooldowns import ExecutorCooldowns
from .delivery import RunDelivery
from .events import EventSequence
from .locals import LocalRuns
from .repositories import RunRepository
from .schedule_http import ScheduleHTTP
from .schedules import ScheduleService
from .services import RunService, Signals
from .sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from .supervisor import RunSupervisor
from .turns import TurnDelegate
from .worker import PATH, WorkerMCP


def _tasks(container: ContainerContract) -> TaskLifecycleContract | None:
    return (
        container.resolve(TaskLifecycleContract)
        if container.bound(TaskLifecycleContract)
        else None
    )


def _service(container: ContainerContract) -> RunService:
    return RunService(
        container.resolve(DatabaseContract),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(HuginnConfig),
        # NOTE: optional, so a deployment with no chat channel still serves runs
        container.resolve(ChannelNotifierContract)
        if container.bound(ChannelNotifierContract)
        else None,
        container.resolve(Logger).bind(component='runs'),
        container.resolve(Signals),
        ExecutorCooldowns(container.resolve(RedisContract)),
        EventSequence(container.resolve(RedisContract)),
        # NOTE: bound by the messages feature; without it runs stream nowhere
        lambda: (
            container.resolve(RunStreamContract)
            if container.bound(RunStreamContract)
            else None
        ),
        lambda: (
            container.resolve(BlobServiceContract)
            if container.bound(BlobServiceContract)
            else None
        ),
        lambda: (
            container.resolve(ConversationAnchorServiceContract)
            if container.bound(ConversationAnchorServiceContract)
            else None
        ),
        interactions=lambda: container.resolve(InteractionServiceContract),
        tasks=lambda: _tasks(container),
        turns=lambda: (
            container.resolve(ScheduledTurnContract)
            if container.bound(ScheduledTurnContract)
            else None
        ),
    )


def _schedules(container: ContainerContract) -> ScheduleService:
    return ScheduleService(
        container.resolve(DatabaseContract),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(HuginnConfig),
        compaction=lambda: container.resolve(ConversationServiceContract),
        turns=lambda: (
            container.resolve(ScheduledTurnContract)
            if container.bound(ScheduledTurnContract)
            else None
        ),
        logger=container.resolve(Logger).bind(component='schedules'),
    )


def _has_schedules(container: ContainerContract) -> bool:
    if not container.bound(ScheduledTurnContract):
        return False
    return container.resolve(ScheduledTurnContract).enabled()


def _supervisor(container: ContainerContract) -> RunSupervisor:
    return RunSupervisor(
        lambda: container.resolve(RunServiceContract),
        lambda: container.resolve(ScheduleServiceContract),
        lambda: container.resolve(RedisContract),
        lambda: container.resolve(DatabaseContract),
        container.resolve(Signals),
        lambda: container.resolve(HuginnConfig),
        container.resolve(Logger).bind(component='runs'),
        pushes=lambda: (
            container.resolve(PushRetentionContract)
            if container.bound(PushRetentionContract)
            else None
        ),
        interactions=lambda: (
            container.resolve(InteractionServiceContract)
            if container.bound(InteractionServiceContract)
            else None
        ),
        chores=lambda: _tasks(container),
        has_schedules=lambda: _has_schedules(container),
    )


def _background(container: ContainerContract) -> TurnWorker:
    return TurnWorker(
        container.collect(TurnSource),
        lambda: container.resolve(DatabaseContract),
        lambda: container.resolve(RunServiceContract),
        lambda: container.resolve(InteractionServiceContract),
        container.resolve(Signals),
        container.resolve(GUIDContract),
        container.resolve(ClockContract),
        container.resolve(Logger).bind(component='background'),
    )


class RunProvider(ProviderContract):
    dependencies = (
        ChannelProvider,
        InteractionProvider,
        BlobProvider,
        ConversationProvider,
        IdentityProvider,
        ClockProvider,
        ConfigProvider,
        DatabaseProvider,
        GUIDProvider,
        LoggingProvider,
        RedisProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(RunDeliveryContract, constructor=RunDelivery, shared=True)
        container.bind(Signals, constructor=Signals, shared=True)
        container.bind(ClaimGateContract, factory=lambda c: c.resolve(Signals))
        container.bind(RunServiceContract, factory=_service, shared=True)
        container.bind(ScheduleServiceContract, factory=_schedules, shared=True)
        container.bind(
            ScheduleHTTP,
            factory=lambda c: ScheduleHTTP(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                c.resolve(HuginnConfig),
                c.resolve(ScheduleServiceContract),
                c.resolve(IdentityResolutionServiceContract),
            ),
            shared=True,
        )
        container.bind(RunSupervisor, factory=_supervisor, shared=True, eager=True)
        container.bind(TurnWorker, factory=_background, shared=True, eager=True)
        container.bind(
            TurnDelegateContract,
            factory=lambda c: TurnDelegate(
                lambda: c.resolve(RunServiceContract),
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                ExecutorCooldowns(c.resolve(RedisContract)),
                logger=c.resolve(Logger),
                blobs=lambda: (
                    c.resolve(BlobServiceContract)
                    if c.bound(BlobServiceContract)
                    else None
                ),
                retention=c.resolve(HuginnConfig).section(BLOBS).retention.inbound,
            ),
            shared=True,
        )
        container.bind(
            LocalRunsContract,
            factory=lambda c: LocalRuns(
                c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                c.resolve(ClockContract),
                lambda: (
                    c.resolve(InteractionServiceContract)
                    if c.bound(InteractionServiceContract)
                    else None
                ),
                c.resolve(Signals),
            ),
            shared=True,
        )
        container.bind(
            RunControlContract,
            factory=lambda c: ChatRuns(lambda: c.resolve(RunServiceContract)),
            shared=True,
        )
        container.bind(
            WorkerMCP,
            factory=lambda c: WorkerMCP(
                lambda: c.resolve(RunServiceContract),
                # NOTE: bound by the MCP feature; without it a run gets only notify_user
                lambda: (
                    c.resolve(WorkerToolsContract)
                    if c.bound(WorkerToolsContract)
                    else None
                ),
                lambda: (
                    c.resolve(ScheduleServiceContract)
                    if c.bound(ScheduleServiceContract)
                    else None
                ),
            ),
            shared=True,
            eager=True,
        )


class RunEndpointProvider(ProviderContract):
    dependencies = (RunProvider, RouterProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .endpoints import router
        from .schedule_endpoints import router as schedule_router

        worker = Router()
        worker.routes.append(
            Route(
                PATH,
                container.resolve(WorkerMCP),
                methods=['GET', 'POST', 'DELETE'],
                include_in_schema=False,
            ),
        )
        routers = container.resolve(RouterContract)
        routers.include(router)
        routers.include(schedule_router)
        routers.include(worker)


class RunCommandProvider(ProviderContract):
    dependencies = (RunProvider, CommandProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .commands import cli

        container.resolve(CommandContract).mount('runs', cli)


__all__ = (
    'AgentRunRecord',
    'RunEndpointProvider',
    'RunProvider',
    'RunRepository',
    'TurnInputRecord',
)
