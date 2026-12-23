from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.features.agents.config import AGENTS, InjectionConfig
from app.features.assets.config import (
    ASSETS,
    MCPAssetSourceConfig,
    missing_settings,
    require_kind,
    require_settings,
)
from app.features.mcp.config import MCP_SERVERS
from app.features.mcp.exceptions import UnknownMCPServerReferenceError

from .exceptions import SkillsNotConfiguredError


class MCPSkillSourceConfig(InjectionConfig):
    kind: Annotated[Literal['mcp'], Field()] = 'mcp'
    server: Annotated[str, Field(min_length=1)]
    list_tool: Annotated[str | None, Field(min_length=1)] = None
    read_tool: Annotated[str | None, Field(min_length=1)] = None
    glob: Annotated[str | None, Field()] = None


class FilesystemSkillSourceConfig(ConfigValue):
    kind: Annotated[Literal['filesystem'], Field()]
    root: Annotated[Path, Field()]
    glob: Annotated[str, Field()] = '**/SKILL.md'

    @model_validator(mode='after')
    def contained_glob(self) -> Self:
        if Path(self.glob).is_absolute() or '..' in Path(self.glob).parts:
            raise ValueError('skill source glob must stay within its root')
        return self


type SkillSourceConfig = Annotated[
    MCPSkillSourceConfig | FilesystemSkillSourceConfig,
    Field(discriminator='kind'),
]


class SkillsConfig(ConfigValue):
    sources: Annotated[dict[str, SkillSourceConfig], Field()] = Field(
        default_factory=dict,
    )
    source: Annotated[SkillSourceConfig | None, Field()] = None

    @model_validator(mode='before')
    @classmethod
    def require_source_shape(cls, value: object) -> object:
        if isinstance(value, dict) and value.keys() & {
            'server',
            'glob',
            'inject',
            'bind',
        }:
            raise ValueError(
                'move skill source fields under skills.source and set kind: mcp',
            )
        if isinstance(value, dict):
            require_kind('source', value.get('source'))
            if isinstance(sources := value.get('sources'), dict):
                for name, source in sources.items():
                    require_kind(f'sources.{name}', source)
        return value

    @model_validator(mode='after')
    def unambiguous_default(self) -> Self:
        if self.source is not None and 'default' in self.sources:
            raise ValueError(
                'skills.source and skills.sources.default cannot both be set;'
                ' move the legacy source to skills.sources.default',
            )
        if any(not name for name in self.sources):
            raise ValueError('skills.sources names must not be empty')
        return self

    @property
    def named_sources(self) -> dict[str, SkillSourceConfig]:
        return (
            {'default': self.source, **self.sources}
            if self.source is not None
            else self.sources
        )

    def resolve_source(self, name: str) -> SkillSourceConfig:
        if (source := self.named_sources.get(name)) is None:
            raise SkillsNotConfiguredError(
                f'skills.sources: source {name!r} is not configured',
            )
        return source


def _describe_skills(config: HuginnConfig) -> list[str]:
    return [
        f'skills.{name}: kind={source.kind} glob={source.glob}'
        for name, source in config.section(SKILLS).named_sources.items()
    ]


def _validate_skill_refs(config: HuginnConfig) -> None:
    sources = effective_skills(config).named_sources
    assets = config.section(ASSETS).sources if ASSETS.key in config.sections else {}
    for name, source in sources.items():
        if (
            isinstance(source, MCPSkillSourceConfig)
            and source.server not in config.section(MCP_SERVERS).root
        ):
            raise UnknownMCPServerReferenceError(
                f'skills.sources.{name}.server: unknown mcp server {source.server!r}',
            )
    for agent_name, agent in config.section(AGENTS).root.items():
        name = agent.skills.source or 'default'
        if name in sources:
            if 'skills' in agent.assets:
                _require_skill_settings(agent_name, name, assets.get(name), sources)
            continue
        if agent.skills.source is not None:
            raise ConfigError(
                f'agents.{agent_name}.skills.source: unknown skill source {name!r};'
                ' configure it in skills.sources',
            )
        if 'skills' in agent.assets:
            raise SkillsNotConfiguredError(
                f'agents.{agent_name}.assets includes skills but skill source'
                f' {name!r} is not configured; set skills.sources.default'
                ' or select a named source with skills.source on the agent',
            )


def _require_skill_settings(
    agent: str,
    name: str,
    asset: object,
    sources: dict[str, SkillSourceConfig],
) -> None:
    source = sources[name]
    if isinstance(asset, MCPAssetSourceConfig):
        path, missing = f'assets.sources.{name}', missing_settings(asset, 'skill')
    elif isinstance(source, MCPSkillSourceConfig):
        path = f'skills.sources.{name}'
        missing = [
            field
            for field in ('list_tool', 'read_tool', 'glob')
            if getattr(source, field) is None
        ]
    else:
        return
    require_settings(agent, 'skills', path, missing)


def effective_skills(config: HuginnConfig) -> SkillsConfig:
    legacy = config.section(SKILLS).named_sources
    sources = dict(legacy)
    assets = config.section(ASSETS).sources if ASSETS.key in config.sections else {}
    for name, source in assets.items():
        if name in sources:
            raise ConfigError(
                f'source {name!r} exists in both skills.sources and assets.sources; migrate it once',
            )
        if isinstance(source, MCPAssetSourceConfig):
            sources[name] = MCPSkillSourceConfig(
                server=source.server,
                glob=source.globs.skill,
                list_tool=source.list_tool,
                read_tool=source.read_tool,
                inject=source.inject,
                bind=source.bind,
            )
        else:
            sources[name] = FilesystemSkillSourceConfig(
                kind='filesystem',
                root=source.root,
                glob=source.globs.skill,
            )
    return SkillsConfig(sources=sources)


SKILLS = SectionSpec(
    'skills',
    SkillsConfig,
    describe=_describe_skills,
    validate=_validate_skill_refs,
)
