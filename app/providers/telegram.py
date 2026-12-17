from typing import override

from pydantic import SecretStr

from app.contracts.channels import ChannelGatewayFactoryContract
from app.core.providers.http import HTTPClientProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.router import RouterProvider
from app.core.providers.temporal import ClockProvider
from app.exts.telegram.gateways import TelegramGatewayFactory
from app.features.channels.telegram.gateways import OutboxGateway
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.channels.telegram.providers import TelegramProvider
from lib.container import ContainerContract, ProviderContract
from lib.http import HTTPClientContract
from lib.observability import Logger
from lib.router import RouterContract
from lib.temporal import ClockContract

# NOTE: the vendor's transport meets the feature here, so the feature never names it


class TelegramGatewayProvider(ProviderContract):
    dependencies = (ClockProvider, HTTPClientProvider, LoggingProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            ChannelGatewayFactoryContract,
            factory=lambda c: OutboxGatewayFactory(c),
            shared=True,
        )


class TelegramEndpointProvider(ProviderContract):
    dependencies = (RouterProvider, TelegramGatewayProvider, TelegramProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        from app.exts.telegram.endpoints import router

        container.resolve(RouterContract).include(router)


class OutboxGatewayFactory(ChannelGatewayFactoryContract):
    def __init__(self, container: ContainerContract) -> None:
        self.container = container

    @override
    def gateway(self, token: SecretStr) -> OutboxGateway:
        base = TelegramGatewayFactory(
            self.container.resolve(HTTPClientContract),
            self.container.resolve(ClockContract),
            logger=self.container.resolve(Logger),
        )
        gateway = base.gateway(token)
        return OutboxGateway(
            gateway,
            self.container.resolve(TelegramOutbox),
            legacy_decision=lambda chat, external, label: self.container.resolve(
                TelegramOutbox,
            ).legacy_decision(token, chat, external, label),
        )
