from typing import override
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ChannelCapabilitiesContract, DeliveryReceiptContract
from app.core.config.registry import HuginnConfig
from app.core.localization import config_localization_defaults
from app.core.settings import HuginnSettings
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract, DatabaseError, DatabaseManager

from .settings import SettingsProvider


class DatabaseProvider(ProviderContract):
    dependencies = (SettingsProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        async def _receipts(session: AsyncSession, event: UUID) -> None:
            if container.bound(DeliveryReceiptContract):
                await container.resolve(DeliveryReceiptContract).settled(session, event)

        def _localization_defaults() -> tuple[str | None, str | None]:
            return config_localization_defaults(
                container.resolve(HuginnConfig)
                if container.bound(HuginnConfig)
                else None,
            )

        def _factory(container: ContainerContract) -> DatabaseManager:
            configured = container.resolve(HuginnSettings).database_urls
            if not configured:
                raise DatabaseError('database urls are not configured')

            return DatabaseManager(
                {name: str(url.get_secret_value()) for name, url in configured.items()},
                session_info={
                    'delivery_receipts': _receipts,
                    'localization_defaults': _localization_defaults,
                    'outbox_delivery': lambda channel: (
                        container.bound(ChannelCapabilitiesContract)
                        and container.resolve(ChannelCapabilitiesContract)
                        .capabilities(channel)
                        .outbox_delivery
                    ),
                },
            )

        container.bind(DatabaseContract, factory=_factory, shared=True)
