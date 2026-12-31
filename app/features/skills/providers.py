from typing import override

from app.core.providers.config import ConfigProvider
from app.core.providers.temporal import ClockProvider
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.providers import AssetsProvider
from app.features.mcp.providers import MCPProvider
from lib.container import ContainerContract, ProviderContract
from lib.temporal import ClockContract

from .repositories import SkillRepositories, SkillRepository
from .sources.assets import AssetSkillSource


class SkillsProvider(ProviderContract):
    dependencies = (AssetsProvider, ClockProvider, ConfigProvider, MCPProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            SkillRepositories,
            factory=lambda c: SkillRepositories(
                lambda name: SkillRepository(
                    AssetSkillSource(c.resolve(AssetsServiceContract), name),
                    c.resolve(ClockContract),
                ),
            ),
            shared=True,
        )
