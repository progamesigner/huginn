from typing import override

from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.providers import AssetsProvider
from lib.container import ContainerContract, ProviderContract

from .repositories import SkillRepositories, SkillRepository
from .sources.assets import AssetSkillSource


class SkillsProvider(ProviderContract):
    dependencies = (AssetsProvider,)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            SkillRepositories,
            factory=lambda c: SkillRepositories(
                lambda name: SkillRepository(
                    AssetSkillSource(c.resolve(AssetsServiceContract), name),
                ),
            ),
            shared=True,
        )
