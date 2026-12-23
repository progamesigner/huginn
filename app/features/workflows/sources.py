from typing import override

from pydantic import ValidationError

from app.features.agents.entities import TurnScope
from app.features.assets.config import AssetsConfig
from app.features.assets.contracts import AssetsServiceContract
from lib.observability import Logger

from .contracts import WorkflowSource
from .entities import WorkflowMeta


class AssetWorkflowSource(WorkflowSource):
    """Workflow files in an asset source, read with the scope of the turn."""

    def __init__(
        self,
        name: str,
        settings: AssetsConfig,
        assets: AssetsServiceContract,
        *,
        logger: Logger,
    ) -> None:
        self.name = name
        self.settings = settings
        self.assets = assets
        self.logger = logger.bind(component='workflows')

    @override
    async def inventory(
        self,
        agent: str,
        scope: TurnScope,
    ) -> tuple[WorkflowMeta, ...]:
        binding = self.settings.binding(self.name, scope)
        if binding is None:
            return ()
        found = []
        for meta in await self.assets.inventory(self.name, 'workflow', binding):
            try:
                found.append(
                    WorkflowMeta.model_validate(
                        {
                            'name': meta.name,
                            'description': meta.frontmatter.get('description'),
                            'source': self.name,
                            'path': meta.path,
                            'binding': binding,
                        },
                    ),
                )
            except ValidationError:
                self.logger.warning(
                    'Skipping workflow with invalid metadata %s',
                    meta.path,
                )
        return tuple(found)

    @override
    async def load(self, meta: WorkflowMeta) -> str | None:
        # NOTE: always a fresh read, so an edited file is never run from the inventory
        document = await self.assets.read_one(self.name, meta.path, meta.binding)
        return None if document is None else document.content
