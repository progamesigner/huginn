from typing import override

from app.core.config.registry import HuginnConfig
from app.core.providers.config import ConfigProvider
from app.features.agents.contracts import WorkflowServiceContract
from app.features.agents.providers import AgentProvider
from app.features.assets.config import asset_settings
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.providers import AssetsProvider
from lib.container import ContainerContract, ProviderContract
from lib.observability import Logger

from .config import WORKFLOWS
from .contracts import WorkflowCatalogServiceContract, WorkflowSource
from .services import WorkflowCatalog, WorkflowEngine
from .sources import AssetWorkflowSource


class WorkflowsProvider(ProviderContract):
    dependencies = (AgentProvider, AssetsProvider, ConfigProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            WorkflowSource,
            factory=lambda c: AssetWorkflowSource(
                c.resolve(HuginnConfig).section(WORKFLOWS).source,
                asset_settings(c.resolve(HuginnConfig)),
                c.resolve(AssetsServiceContract),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
        container.bind(
            WorkflowCatalogServiceContract,
            factory=lambda c: WorkflowCatalog(
                c.resolve(HuginnConfig).section(WORKFLOWS),
                c.resolve(WorkflowSource),
            ),
            shared=True,
        )
        container.bind(
            WorkflowServiceContract,
            factory=lambda c: WorkflowEngine(
                c.resolve(HuginnConfig).section(WORKFLOWS),
                logger=c.resolve(Logger),
            ),
            shared=True,
        )
