from collections.abc import Mapping
from typing import Annotated, override

from pydantic import Field, JsonValue

from app.features.agents.config import AgentConfig
from app.features.agents.contracts import (
    ToolHarvest,
    ToolOutput,
    ToolParams,
    ToolSource,
    TypedTool,
)
from app.features.agents.entities import TurnScope
from lib.observability import Logger

from .config import (
    AssetsConfig,
    FilesystemAssetSourceConfig,
    MCPAssetSourceConfig,
)
from .contracts import AssetsServiceContract
from .entities import AssetMeta

_LIBRARY = 'skills'


def _describe(inventory: tuple[AssetMeta, ...]) -> str:
    intro = (
        'Load specialized, step-by-step instructions for a task on demand.'
        ' Call this before a task that matches one of the available skills.'
    )
    if not inventory:
        return f'{intro} No skills are currently available.'

    entries = '\n'.join(
        f'  <skill name={meta.name!r}>{meta.frontmatter.get("description") or meta.name}</skill>'
        for meta in inventory
    )
    return f'{intro}\n<skills>\n{entries}\n</skills>'


class SkillParams(ToolParams):
    name: Annotated[str, Field(description='The name of the skill to load')]


class SkillTool(TypedTool[SkillParams]):
    name = 'skill'
    params = SkillParams

    available: frozenset[str]
    scope: dict[str, JsonValue]

    def __init__(
        self,
        assets: AssetsServiceContract,
        source: str,
        inventory: tuple[AssetMeta, ...],
        scope: Mapping[str, JsonValue],
    ) -> None:
        self.assets = assets
        self.source = source
        self.available = frozenset(meta.name for meta in inventory)
        self.scope = dict(scope)
        self.description = _describe(inventory)

    @override
    async def run(self, params: SkillParams) -> ToolOutput:
        if params.name in self.available:
            asset = await self.assets.load(
                self.source,
                'skill',
                params.name,
                self.scope,
            )
            if asset is not None:
                return asset.body
        offered = ', '.join(sorted(self.available)) or 'none'
        return f'unknown skill {params.name!r}; available: {offered}'


class SkillToolSource(ToolSource):
    logger: Logger
    config: AssetsConfig

    def __init__(
        self,
        assets: AssetsServiceContract,
        config: AssetsConfig,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='skills')
        self.config = config
        self.assets = assets

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        if 'skills' not in agent.assets:
            return ToolHarvest()

        source_name = agent.skills.source or 'default'
        source = self.config.resolve_source(source_name)
        inject = self.config.binding(source_name, scope)
        if inject is None:
            self.logger.info(
                'skill library omitted because bound keys are unavailable: %s',
                ', '.join(sorted(source.bind))
                if isinstance(source, MCPAssetSourceConfig)
                else '',
            )
            return ToolHarvest()

        try:
            inventory = await self.assets.inventory(source_name, 'skill', inject)
        except Exception:
            if isinstance(source, FilesystemAssetSourceConfig):
                raise
            self.logger.exception(
                'Could not read the skill inventory; offering no skills',
            )
            return ToolHarvest(unreachable=(_LIBRARY,))

        allow = agent.skills.allow
        selected = tuple(meta for meta in inventory if not allow or meta.name in allow)
        tool = SkillTool(self.assets, source_name, selected, inject)
        return ToolHarvest(tools=((tool.name, tool),))
