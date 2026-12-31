from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, JsonValue, model_validator

from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.features.agents.config import AGENTS, InjectionConfig
from app.features.agents.entities import TurnScope, resolve_bindings
from app.features.mcp.config import MCP_SERVERS
from app.features.mcp.entities import MUTATING_TOOLS

from .entities import AssetKind, ConfigName


def _contained(value: str) -> None:
    if Path(value).is_absolute() or '..' in Path(value).parts:
        raise ValueError('asset glob must stay within its root')


class AssetGlobs(ConfigValue):
    skill: Annotated[str | None, Field(min_length=1)] = None
    command: Annotated[str | None, Field(min_length=1)] = None
    subagent: Annotated[str | None, Field(min_length=1)] = None
    workflow: Annotated[str | None, Field(min_length=1)] = None

    @model_validator(mode='after')
    def contained(self) -> Self:
        for value in (self.skill, self.command, self.subagent, self.workflow):
            if value is not None:
                _contained(value)
        return self

    def for_kind(self, kind: AssetKind) -> str | None:
        return {
            'skill': self.skill,
            'command': self.command,
            'subagent': self.subagent,
            'workflow': self.workflow,
        }[kind]


class FilesystemAssetGlobs(AssetGlobs):
    skill: Annotated[str, Field(min_length=1)] = 'skills/**/SKILL.md'
    command: Annotated[str, Field(min_length=1)] = 'commands/*.md'
    subagent: Annotated[str, Field(min_length=1)] = 'agents/*/PROMPT.md'
    workflow: Annotated[str, Field(min_length=1)] = 'workflows/*.md'


def _document_path(value: str) -> str:
    _contained(value)
    if not value.casefold().endswith(('.json', '.md')):
        raise ValueError('a configuration document must be a .json or .md file')
    return value


type DocumentPath = Annotated[str, AfterValidator(_document_path)]


class DocumentPaths(ConfigValue):
    permissions: DocumentPath | None = None
    hooks: DocumentPath | None = None
    mcp: DocumentPath | None = None

    def for_name(self, name: ConfigName) -> str | None:
        return {
            'permissions': self.permissions,
            'hooks': self.hooks,
            'mcp': self.mcp,
        }[name]

    def configured(self) -> tuple[str, ...]:
        return tuple(filter(None, (self.permissions, self.hooks, self.mcp)))


class FilesystemDocumentPaths(DocumentPaths):
    permissions: DocumentPath | None = 'permissions.json'
    hooks: DocumentPath | None = 'hooks.json'
    mcp: DocumentPath | None = 'mcp.json'


class WriteArguments(ConfigValue):
    """What the write tool calls each thing it needs."""

    path: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]
    expected_version: Annotated[str, Field(min_length=1)]
    expected_absent: Annotated[str, Field(min_length=1)]

    def names(self) -> tuple[str, ...]:
        return (self.path, self.content, self.expected_version, self.expected_absent)


class MCPAssetSourceConfig(InjectionConfig):
    """A library read over MCP; what an enabled kind needs is checked separately."""

    kind: Annotated[Literal['mcp'], Field()] = 'mcp'
    server: Annotated[str, Field(min_length=1)]
    list_tool: Annotated[str | None, Field(min_length=1)] = None
    read_tool: Annotated[str | None, Field(min_length=1)] = None
    # Further tools that only read, so the path guard lets them name protected paths.
    # Lax so a YAML list loads: AssetsConfig's before validator loses JSON mode.
    read_only_tools: Annotated[
        tuple[Annotated[str, Field(min_length=1)], ...],
        Field(strict=False),
    ] = ()
    globs: Annotated[AssetGlobs, Field()] = Field(default_factory=AssetGlobs)
    brief_path: Annotated[str | None, Field(min_length=1)] = None
    documents: Annotated[DocumentPaths, Field()] = Field(default_factory=DocumentPaths)
    write_tool: Annotated[str | None, Field(min_length=1)] = None
    write_arguments: Annotated[WriteArguments | None, Field()] = None
    scope_key: Annotated[str | None, Field(min_length=1)] = None
    shared_documents: Annotated[bool, Field()] = False
    command_agent_field: Annotated[bool, Field()] = False

    @model_validator(mode='after')
    def usable_documents(self) -> Self:
        if self.documents.configured() and self.read_tool is None:
            raise ValueError('documents need read_tool')
        writers = MUTATING_TOOLS | frozenset(filter(None, (self.write_tool,)))
        if refused := sorted(writers.intersection(self.read_only_tools)):
            raise ValueError(f'read_only_tools names tools that write: {refused}')
        if (self.write_tool is None) != (self.write_arguments is None):
            raise ValueError('set write_tool and write_arguments together')
        if self.write_arguments is not None:
            names = self.write_arguments.names()
            if len(set(names)) != len(names) or set(names) & (
                self.inject.keys() | self.bind.keys()
            ):
                raise ValueError('write arguments overlap each other or the scope')
        return self

    def reads_documents(self, turn: TurnScope) -> bool:
        """Only a library known to be one person's configures turns, unless opted in."""
        if self.shared_documents:
            return True
        key = self.scope_key
        return (
            key is not None
            and (binding := self.bind.get(key)) is not None
            and turn.private_binding(key, binding)
        )


def missing_settings(
    source: MCPAssetSourceConfig,
    kind: AssetKind | Literal['brief'],
) -> list[str]:
    if kind == 'brief':
        needed = {'read_tool': source.read_tool, 'brief_path': source.brief_path}
    else:
        needed = {
            'list_tool': source.list_tool,
            'read_tool': source.read_tool,
            f'globs.{kind}': source.globs.for_kind(kind),
        }
    return [name for name, value in needed.items() if value is None]


def require_settings(agent: str, enabled: str, path: str, missing: list[str]) -> None:
    if missing:
        raise ConfigError(
            f'agents.{agent}.assets includes {enabled}: {path} is missing'
            f' {", ".join(missing)}',
        )


class FilesystemAssetSourceConfig(ConfigValue):
    brief_path: Annotated[str, Field(min_length=1)] = 'AGENTS.md'

    kind: Annotated[Literal['filesystem'], Field()]
    root: Annotated[Path, Field()]
    globs: Annotated[FilesystemAssetGlobs, Field()] = Field(
        default_factory=FilesystemAssetGlobs,
    )

    documents: Annotated[FilesystemDocumentPaths, Field()] = Field(
        default_factory=FilesystemDocumentPaths,
    )
    shared_documents: Annotated[bool, Field()] = False
    command_agent_field: Annotated[bool, Field()] = False

    def reads_documents(self, turn: TurnScope) -> bool:
        return self.shared_documents

    @model_validator(mode='after')
    def contained_brief(self) -> Self:
        _contained(self.brief_path)
        return self


type AssetSourceConfig = Annotated[
    MCPAssetSourceConfig | FilesystemAssetSourceConfig,
    Field(discriminator='kind'),
]


def require_kind(name: str, source: object) -> None:
    if isinstance(source, dict) and 'kind' not in source:
        raise ValueError(
            f'{name}: set kind to mcp or filesystem',
        )


class AssetsConfig(ConfigValue):
    sources: Annotated[dict[str, AssetSourceConfig], Field()] = Field(
        default_factory=dict,
    )
    max_entries: Annotated[int, Field(gt=0)] = 256
    max_file_bytes: Annotated[int, Field(gt=0)] = 64 * 1024
    max_files: Annotated[int, Field(gt=0)] = 64
    max_description: Annotated[int, Field(gt=0)] = 300
    max_descriptions: Annotated[int, Field(gt=0)] = 12_000

    @model_validator(mode='before')
    @classmethod
    def tagged(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(
            sources := value.get('sources'),
            dict,
        ):
            for name, source in sources.items():
                require_kind(f'sources.{name}', source)
        return value

    @model_validator(mode='after')
    def named(self) -> Self:
        if any(not name.strip() for name in self.sources):
            raise ValueError('asset source names must not be empty')
        return self

    def resolve_source(self, name: str) -> AssetSourceConfig:
        if name not in self.sources:
            raise ConfigError(f'assets.sources: unknown source {name!r}')
        return self.sources[name]

    def binding(self, name: str, scope: TurnScope) -> dict[str, JsonValue] | None:
        source = self.resolve_source(name)
        return (
            resolve_bindings(source.inject, source.bind, scope)
            if isinstance(source, MCPAssetSourceConfig)
            else {}
        )


def _validate(config: HuginnConfig) -> None:
    assets = config.section(ASSETS)
    for name, source in assets.sources.items():
        if isinstance(source, MCPAssetSourceConfig):
            servers = config.section(MCP_SERVERS).root
            if source.server not in servers:
                raise ConfigError(
                    f'assets.sources.{name}: unknown server {source.server!r}',
                )
            assets.sources[name] = source.with_defaults(
                servers[source.server],
                f'assets.sources.{name}',
            )
    for name, agent in config.section(AGENTS).root.items():
        for kind in ('skills', 'commands', 'subagents', 'brief'):
            setting = getattr(agent, kind, None)
            if setting is not None and (
                kind in agent.assets or setting.source is not None
            ):
                if (
                    kind == 'subagents'
                    and setting.definitions
                    and setting.source is None
                    and 'default' not in assets.sources
                ):
                    continue
                source_name = setting.source or 'default'
                source = assets.resolve_source(source_name)
                if kind in agent.assets and isinstance(source, MCPAssetSourceConfig):
                    asset_kind = (
                        'skill'
                        if kind == 'skills'
                        else 'command'
                        if kind == 'commands'
                        else 'subagent'
                        if kind == 'subagents'
                        else 'brief'
                    )
                    require_settings(
                        name,
                        kind,
                        f'assets.sources.{source_name}',
                        missing_settings(source, asset_kind),
                    )
                if (
                    kind == 'brief'
                    and setting.writable
                    and not isinstance(source, MCPAssetSourceConfig)
                ):
                    raise ConfigError(
                        f'agents.{name}.brief: writable requires an MCP source',
                    )


ASSETS = SectionSpec('assets', AssetsConfig, validate=_validate)


def asset_settings(config: HuginnConfig) -> AssetsConfig:
    # A directly supplied config may omit optional sections, just as YAML may.
    return config.section(ASSETS) if ASSETS.key in config.sections else AssetsConfig()
