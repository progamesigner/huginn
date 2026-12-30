from datetime import timedelta
from typing import override

from app.contracts.channels import (
    ChannelCapabilitiesContract,
    ChannelGatewayFactoryContract,
    ChannelMessageHandlerContract,
    ChannelNotifierContract,
    ChatExclusiveContract,
    TurnInputsContract,
)
from app.contracts.runs import (
    ClaimGateContract,
    LocalRunsContract,
    RunControlContract,
    RunDeliveryContract,
)
from app.contracts.tasks import WorkControlContract
from app.core.config.registry import HuginnConfig
from app.core.providers.command import CommandProvider
from app.core.providers.config import ConfigProvider
from app.core.providers.http import HTTPClientProvider
from app.core.providers.redis import RedisProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.config import DEFAULTS
from app.features.agents.contracts import (
    ScopedCommandsServiceContract,
    TurnServiceContract,
)
from app.features.agents.providers import TurnProvider
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS
from app.features.channels.contracts import TranscriptionServiceContract
from app.features.channels.registry import CommandRegistry
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.providers import ConversationProvider, OutboxService
from app.features.identities.contracts import (
    IdentityMenuRefreshServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionProvider
from lib.command import CommandContract
from lib.concurrency import TaskSupervisor, TaskSupervisorContract
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.http import HTTPClientContract
from lib.observability import Logger
from lib.redis import RedisContract
from lib.temporal import ClockContract

from .actor import TelegramChatActor
from .menus import TelegramMenuService
from .notifier import OutboxNotifier, TelegramCapabilities
from .outbox import TelegramOutbox
from .recovery import TelegramRecovery
from .repositories import TelegramDeliveryRepository
from .rooms import TelegramRooms
from .service import TelegramMessageHandler
from .turns import TelegramTurnProcessor

_TURN_LIMIT = 32
_TURN_GRACE = timedelta(seconds=60)


def _actor(container: ContainerContract) -> TelegramChatActor:
    return TelegramChatActor(
        container.resolve(RedisContract),
        container.resolve(TelegramTurnProcessor),
        inputs=lambda: container.resolve(TurnInputsContract),
        runs=lambda: container.resolve(LocalRunsContract),
        config=lambda: container.resolve(HuginnConfig),
        logger=container.resolve(Logger),
    )


def _turns(container: ContainerContract) -> TelegramTurnProcessor:
    gateways = container.resolve(ChannelGatewayFactoryContract)
    return TelegramTurnProcessor(
        min_rounds=lambda: (
            container.resolve(HuginnConfig).section(DEFAULTS).discussion.min_rounds
        ),
        channels=lambda: container.resolve(HuginnConfig).section(CHANNELS).root,
        turns=container.resolve(TurnServiceContract),
        commands=container.resolve(CommandRegistry),
        identities=container.resolve(IdentityResolutionServiceContract),
        gateway=lambda channel: gateways.gateway(channel.token),
        transcription=container.resolve(TranscriptionServiceContract),
        logger=container.resolve(Logger),
        scoped_commands=container.resolve(ScopedCommandsServiceContract)
        if container.bound(ScopedCommandsServiceContract)
        else None,
        menus=container.resolve(TelegramMenuService),
        anchors=lambda: (
            container.resolve(ConversationAnchorServiceContract)
            if container.bound(ConversationAnchorServiceContract)
            else None
        ),
        interactions=lambda: (
            container.resolve(InteractionServiceContract)
            if container.bound(InteractionServiceContract)
            else None
        ),
        runs=lambda: (
            container.resolve(RunControlContract)
            if container.bound(RunControlContract)
            else None
        ),
        work=lambda: (
            container.resolve(WorkControlContract)
            if container.bound(WorkControlContract)
            else None
        ),
    )


def _recovery(container: ContainerContract) -> TelegramRecovery:
    return TelegramRecovery(
        lambda: container.resolve(HuginnConfig),
        lambda: container.resolve(TelegramChatActor),
        container.resolve(TelegramOutbox),
        container.resolve(TaskSupervisorContract),
        logger=container.resolve(Logger),
        local=lambda: (
            container.resolve(LocalRunsContract)
            if container.bound(LocalRunsContract)
            else None
        ),
        runs=lambda: (
            container.resolve(RunControlContract)
            if container.bound(RunControlContract)
            else None
        ),
        interactions=lambda: (
            container.resolve(InteractionServiceContract)
            if container.bound(InteractionServiceContract)
            else None
        ),
    )


def _handler(container: ContainerContract) -> TelegramMessageHandler:
    return TelegramMessageHandler(
        config=container.resolve(HuginnConfig),
        redis=container.resolve(RedisContract),
        gateways=container.resolve(ChannelGatewayFactoryContract),
        clock=container.resolve(ClockContract),
        actor=container.resolve(TelegramChatActor),
        rooms=lambda: TelegramRooms(container.resolve(DatabaseContract)),
        menus=container.resolve(TelegramMenuService),
        accepting=lambda: container.resolve(ClaimGateContract).accepting(),
        supervisor=container.resolve(TaskSupervisorContract),
        logger=container.resolve(Logger),
        identities=lambda: container.resolve(IdentityResolutionServiceContract),
        interactions=lambda: (
            container.resolve(InteractionServiceContract)
            if container.bound(InteractionServiceContract)
            else None
        ),
    )


class TelegramProvider(ProviderContract):
    dependencies = (
        InteractionProvider,
        ClockProvider,
        ConfigProvider,
        ConversationProvider,
        HTTPClientProvider,
        IdentityProvider,
        RedisProvider,
        TurnProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            TaskSupervisorContract,
            instance=TaskSupervisor(
                limit=_TURN_LIMIT,
                grace=_TURN_GRACE,
                logger=container.resolve(Logger).bind(component='telegram'),
            ),
        )
        container.bind(
            TelegramMenuService,
            factory=lambda c: TelegramMenuService(
                c.resolve(ScopedCommandsServiceContract)
                if c.bound(ScopedCommandsServiceContract)
                else None,
                c.resolve(CommandRegistry),
                lambda: c.resolve(IdentityResolutionServiceContract),
                c.resolve(ChannelGatewayFactoryContract),
                logger=c.resolve(Logger),
                config=c.resolve(HuginnConfig),
            ),
            shared=True,
        )
        container.bind(
            IdentityMenuRefreshServiceContract,
            factory=lambda c: c.resolve(TelegramMenuService),
            shared=True,
        )
        container.bind(TelegramTurnProcessor, factory=_turns)
        container.bind(TelegramChatActor, factory=_actor, shared=True)
        container.bind(
            ChatExclusiveContract,
            factory=lambda c: c.resolve(TelegramChatActor),
            shared=True,
        )
        container.bind(TelegramMessageHandler, factory=_handler)
        container.bind(ChannelMessageHandlerContract, factory=_handler)
        container.bind(
            ChannelCapabilitiesContract,
            factory=lambda c: TelegramCapabilities(c.resolve(HuginnConfig)),
            shared=True,
        )
        container.bind(
            TelegramOutbox,
            factory=lambda c: TelegramOutbox(
                lambda: c.resolve(HuginnConfig),
                lambda: c.resolve(DatabaseContract),
                c.resolve(GUIDContract),
                lambda: c.resolve(BlobServiceContract),
                lambda: c.resolve(OutboxService),
                TelegramDeliveryRepository(c.resolve(HTTPClientContract)),
                clock=c.resolve(ClockContract),
                runs=lambda: (
                    c.resolve(RunDeliveryContract)
                    if c.bound(RunDeliveryContract)
                    else None
                ),
            ),
            shared=True,
            eager=True,
        )
        container.bind(TelegramRecovery, factory=_recovery, shared=True, eager=True)
        container.bind(
            ChannelNotifierContract,
            factory=lambda c: OutboxNotifier(
                c.resolve(HuginnConfig),
                c.resolve(TelegramOutbox),
            ),
            shared=True,
        )


class TelegramCommandProvider(ProviderContract):
    dependencies = (CommandProvider, ConfigProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from .commands import cli

        container.resolve(CommandContract).mount('telegram', cli)
