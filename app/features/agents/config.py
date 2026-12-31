import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Literal, Self, override

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    JsonValue,
    RootModel,
    ValidationError,
    model_validator,
)

from app.contracts.auth import RouterEngine
from app.contracts.runs import ExecutorSelection
from app.core.config.exceptions import ConfigError, InvalidConfigError
from app.core.config.llm import parse_model_ref
from app.core.config.providers import decision_providers, llm_providers
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.core.config.types import BindingExpr, DurationSeconds, ScalarValue
from app.core.executors import unique_executor_targets
from app.core.localization import LocaleSetting, TimeZoneSetting
from lib.decision import MAX_CHOICES
from lib.llm import Effort, ModelRef
from lib.llm.catalog import supported_efforts

from .exceptions import (
    AgentError,
    AmbiguousInstructionsError,
    MissingModelError,
    ProviderModelMismatchError,
    ReservedAgentNameError,
    RouterShadowError,
    RouterThresholdError,
    TooManyRouterCandidatesError,
    UnknownAgentReferenceError,
    UnknownProviderReferenceError,
)

# NOTE: the answer that means no agent fits; it takes one of the choices a decision
# offers, so one fewer is left for agents
NO_AGENT = '__none__'
MAX_ROUTED_AGENTS = MAX_CHOICES - 1


class DiscussionLimits(ConfigValue):
    autonomous: bool = Field(default=False, strict=True)
    min_agents: int = Field(default=2, ge=2)
    max_agents: int = Field(default=8, ge=2)
    min_rounds: int = Field(default=1, ge=1)
    max_rounds: int = Field(default=4, ge=1)

    @model_validator(mode='after')
    def ordered(self) -> Self:
        if self.min_agents > self.max_agents:
            raise ValueError('min_agents cannot exceed max_agents')
        if self.min_rounds > self.max_rounds:
            raise ValueError('min_rounds cannot exceed max_rounds')
        return self

    def allows_agents(self, count: int) -> bool:
        return self.min_agents <= count <= self.max_agents

    def allows_rounds(self, count: int) -> bool:
        return self.min_rounds <= count <= self.max_rounds


class DefaultsConfig(ConfigValue):
    discussion: DiscussionLimits = Field(default_factory=DiscussionLimits)
    locale: LocaleSetting | None = None
    time_zone: TimeZoneSetting | None = None
    model: Annotated[str | None, Field()] = None
    router_prompt: Annotated[str | None, Field()] = None
    router_instructions: Annotated[str | None, Field(min_length=1)] = None
    max_completion_tokens: Annotated[int | None, Field(gt=0)] = None
    max_iterations: Annotated[int | None, Field(gt=0)] = None
    turn_timeout: Annotated[DurationSeconds | None, Field()] = None


type BindingSource = BindingExpr
type AgentAsset = Literal['skills', 'commands', 'subagents', 'brief']


class InjectionConfig(ConfigValue):
    inject: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)
    bind: Annotated[dict[str, BindingSource], Field()] = Field(default_factory=dict)

    @model_validator(mode='after')
    def disjoint_injection(self) -> Self:
        if overlap := sorted(self.inject.keys() & self.bind.keys()):
            raise ValueError(f'inject and bind overlap: {", ".join(overlap)}')
        return self

    def with_defaults(self, defaults: InjectionConfig, path: str) -> Self:
        try:
            return type(self).model_validate(
                {
                    **self.model_dump(),
                    'inject': defaults.inject | self.inject,
                    'bind': defaults.bind | self.bind,
                },
            )
        except ValidationError as error:
            raise InvalidConfigError(f'{path}: {error.errors()[0]["msg"]}') from error


class ToolRef(InjectionConfig):
    name: Annotated[str, Field()]
    params: Annotated[dict[str, JsonValue], Field()] = Field(default_factory=dict)


type ToolRefValue = Annotated[
    ToolRef,
    BeforeValidator(
        lambda ref: {'name': ref} if isinstance(ref, str) else ref,
        json_schema_input_type=str | ToolRef,
    ),
]


class MCPRef(InjectionConfig):
    allow: Annotated[tuple[str, ...], Field()] = ()
    delegate: Annotated[tuple[str, ...], Field()] = ()

    @model_validator(mode='after')
    def delegates_allowed(self) -> Self:
        if 'allow' in self.model_fields_set and (
            missing := sorted(set(self.delegate) - set(self.allow))
        ):
            raise ValueError(f'delegate tools must be allowed: {", ".join(missing)}')
        return self

    @override
    def with_defaults(self, defaults: InjectionConfig, path: str) -> Self:
        try:
            effective = type(self).model_validate(
                {
                    'allow': (),
                    'delegate': (),
                    **defaults.model_dump(include={'allow', 'delegate'}),
                    **self.model_dump(exclude_unset=True),
                },
            )
        except ValidationError as error:
            raise InvalidConfigError(f'{path}: {error.errors()[0]["msg"]}') from error
        return InjectionConfig.with_defaults(effective, defaults, path)


def _parse_mcp_ref(value: object) -> MCPRef:
    if isinstance(value, MCPRef):
        return value
    if isinstance(value, (list, tuple)):
        value = {'allow': value}
    return MCPRef.model_validate_json(json.dumps(value))


type MCPRefValue = Annotated[
    MCPRef,
    BeforeValidator(
        _parse_mcp_ref,
        json_schema_input_type=list[str] | MCPRef,
    ),
]


class RouterShadowConfig(ConfigValue):
    model: Annotated[str, Field()]


class RouterConfig(ConfigValue):
    engine: Annotated[RouterEngine, Field()] = 'llm'
    history_turns: Annotated[int | None, Field(ge=0)] = None
    fallback: Annotated[str, Field()]
    model: Annotated[str | None, Field()] = None
    min_confidence: Annotated[float | None, Field(ge=0, le=1)] = None
    min_margin: Annotated[float | None, Field(ge=0, le=1)] = None
    shadow: Annotated[RouterShadowConfig | None, Field()] = None

    @property
    def has_thresholds(self) -> bool:
        return self.min_confidence is not None or self.min_margin is not None


class SkillsConfig(ConfigValue):
    source: Annotated[str | None, Field(min_length=1)] = None
    allow: Annotated[tuple[str, ...], Field()] = ()


class SubagentDefinitionConfig(ConfigValue):
    description: Annotated[str, Field(min_length=1)]
    instructions: Annotated[str, Field(min_length=1)]
    model: Annotated[str | None, Field()] = None
    tools: Annotated[tuple[str, ...] | None, Field()] = None
    max_iterations: Annotated[int | None, Field(gt=0)] = None
    max_completion_tokens: Annotated[int | None, Field(gt=0)] = None
    turn_timeout: Annotated[float | None, Field(gt=0)] = None


class SubagentsConfig(SkillsConfig):
    max_concurrency: Annotated[int, Field(gt=0)] = 1
    definitions: Annotated[dict[str, SubagentDefinitionConfig], Field()] = Field(
        default_factory=dict,
    )


class DocumentsConfig(ConfigValue):
    # NOTE: the library whose permissions, hooks and mcp documents apply; `default` if unset
    source: Annotated[str | None, Field(min_length=1)] = None


class BriefConfig(ConfigValue):
    writable: Annotated[bool, Field()] = False
    source: Annotated[str | None, Field(min_length=1)] = None
    # Handles that may update a shared brief, one not bound to the sender.
    writers: Annotated[tuple[str, ...], Field()] = ()


def _unique_use(
    entries: tuple[str | ExecutorSelection, ...],
) -> tuple[str | ExecutorSelection, ...]:
    unique_executor_targets(
        tuple(entry for entry in entries if isinstance(entry, ExecutorSelection)),
    )
    return entries


type UseChain = Annotated[
    tuple[str | ExecutorSelection, ...],
    Field(min_length=1),
    AfterValidator(_unique_use),
]


class ProfilesConfig(RootModel[dict[str, UseChain]]):
    pass


class GroupCapabilities(ConfigValue):
    tools: tuple[str, ...] = ()
    mcp: dict[str, Annotated[tuple[str, ...], Field(min_length=1)]] = Field(
        default_factory=dict,
    )
    runner: ExecutorSelection | None = None

    @model_validator(mode='after')
    def explicit_grants(self) -> Self:
        if self.runner and (self.tools or self.mcp):
            raise ValueError('group.runner cannot borrow group tools or MCP')
        for names in (self.tools, *self.mcp.values()):
            if len(set(names)) != len(names) or any(
                not name.strip() or name == '*' for name in names
            ):
                raise ValueError('Group grants require unique, explicit names')
        return self


class AgentConfig(ConfigValue):
    group: GroupCapabilities = Field(default_factory=GroupCapabilities)

    vars: Annotated[dict[str, ScalarValue], Field()] = Field(default_factory=dict)
    description: Annotated[str, Field()]
    use: Annotated[UseChain | None, Field()] = None
    effort: Annotated[Effort | None, Field()] = None
    claim_timeout: Annotated[DurationSeconds, Field()] = 45.0
    max_completion_tokens: Annotated[int | None, Field(gt=0)] = None
    max_iterations: Annotated[int | None, Field(gt=0)] = None
    turn_timeout: Annotated[DurationSeconds | None, Field()] = None
    tool_timeout: Annotated[DurationSeconds | None, Field()] = None
    instructions: Annotated[str | None, Field()] = None
    instructions_file: Annotated[str | None, Field()] = None
    tools: Annotated[tuple[ToolRefValue, ...], Field()] = ()
    mcp: Annotated[dict[str, MCPRefValue], Field()] = Field(default_factory=dict)
    assets: Annotated[tuple[AgentAsset, ...], Field()] = ()
    hooks: Annotated[tuple[str, ...], Field()] = ()
    skills: Annotated[SkillsConfig, Field()] = Field(default_factory=SkillsConfig)
    commands: Annotated[SkillsConfig, Field()] = Field(default_factory=SkillsConfig)
    subagents: Annotated[SubagentsConfig, Field()] = Field(
        default_factory=SubagentsConfig,
    )
    brief: Annotated[BriefConfig, Field()] = Field(default_factory=BriefConfig)
    documents: Annotated[DocumentsConfig, Field()] = Field(
        default_factory=DocumentsConfig,
    )

    @property
    def allows_discussion(self) -> bool:
        return not (
            self.tools
            or self.mcp
            or self.hooks
            or self.assets
            or self.subagents.definitions
            or any(not isinstance(entry, str) for entry in self.use or ())
        )

    @model_validator(mode='after')
    def asset_switches(self) -> Self:
        if len(set(self.assets)) != len(self.assets):
            raise ValueError('assets must contain unique kinds')
        if self.brief.writable and 'brief' not in self.assets:
            raise ValueError('brief.writable requires brief in assets')
        return self


class AgentConfigList(RootModel[dict[str, AgentConfig]]):
    pass


def _describe_agent(name: str, agent: AgentConfig, defaults: DefaultsConfig) -> str:
    ref = next((entry for entry in agent.use or () if isinstance(entry, str)), None)
    model = ref or defaults.model or 'default'
    tools = ', '.join(tool.name for tool in agent.tools) or 'none'
    servers = ', '.join(agent.mcp) or 'none'
    return f'  {name}: model={model} tools={tools} mcp={servers}'


def _describe_agents(config: HuginnConfig) -> list[str]:
    # NOTE: instructions are secrets by policy; the summary must never echo them
    agents = config.section(AGENTS).root
    lines = [f'agents ({len(agents)}):']
    lines.extend(
        _describe_agent(name, agent, config.section(DEFAULTS))
        for name, agent in agents.items()
    )
    return lines


def _validate_agents(config: HuginnConfig) -> None:
    for agent_name, agent in config.section(AGENTS).root.items():
        base = f'agents.{agent_name}'

        if (agent.instructions is None) == (agent.instructions_file is None):
            raise AmbiguousInstructionsError(
                f'{base}: exactly one of instructions/instructions_file is required',
            )

        if (
            agent.group.runner or agent.group.tools or agent.group.mcp
        ) and not agent.allows_discussion:
            raise InvalidConfigError(
                f'{base}.group requires a model agent without private capabilities',
            )
        entries = agent.use
        if entries is None:
            ref = resolve_selection(None, config.section(DEFAULTS), f'{base}.use')
            validate_selection(config, f'{base}.use', ref, effort=agent.effort)
        for index, entry in enumerate(entries or ()):
            if isinstance(entry, str):
                path = f'{base}.use[{index}]'
                validate_selection(
                    config,
                    path,
                    parse_model_ref(entry, path),
                    effort=agent.effort,
                )
        for name, entry in agent.subagents.definitions.items():
            if entry.model is not None:
                path = f'{base}.subagents.definitions.{name}.model'
                validate_selection(config, path, parse_model_ref(entry.model, path))


def _validate_profiles(config: HuginnConfig) -> None:
    for name, entries in config.section(PROFILES).root.items():
        for index, entry in enumerate(entries):
            if isinstance(entry, str):
                path = f'profiles.{name}[{index}]'
                validate_selection(config, path, parse_model_ref(entry, path))


def _validate_defaults(config: HuginnConfig) -> None:
    if (model := config.section(DEFAULTS).model) is not None:
        validate_selection(
            config,
            'defaults.model',
            parse_model_ref(model, 'defaults.model'),
        )


def build_sections() -> Iterator[SectionSpec[BaseModel]]:
    yield replace(PROFILES, validate=_validate_profiles)
    yield replace(AGENTS, validate=_validate_agents)
    yield replace(DEFAULTS, validate=_validate_defaults)


def resolve_selection(
    model: str | None,
    defaults: DefaultsConfig,
    path: str = 'model',
) -> ModelRef:
    resolved = model if model is not None else defaults.model
    if resolved is None:
        raise MissingModelError(
            f'{path}: no model configured; set the model or defaults.model',
        )
    return parse_model_ref(resolved, path)


def resolve_agent_selection(
    agent: AgentConfig,
    defaults: DefaultsConfig,
    path: str = 'model',
) -> ModelRef:
    model = next((entry for entry in agent.use or () if isinstance(entry, str)), None)
    return resolve_selection(model, defaults, path)


def validate_selection(
    config: HuginnConfig,
    path: str,
    ref: ModelRef,
    *,
    effort: Effort | None = None,
) -> None:
    providers = llm_providers(config)
    if (provider := providers.get(ref.provider or '')) is None:
        raise UnknownProviderReferenceError(
            f'{path}: unknown provider {ref.provider!r}',
        )
    if provider.models is not None and ref.model not in provider.models:
        raise ProviderModelMismatchError(
            f'{path}: provider {ref.provider!r} does not list {ref.model!r}',
        )

    if effort is not None:
        levels = supported_efforts(provider.adapter, ref.model)
        if effort not in levels:
            raise InvalidConfigError(
                f'{path}: {provider.adapter} effort must be one of {", ".join(levels)}',
            )


def validate_agent_reference(
    agents: Mapping[str, object],
    path: str,
    agent: str,
) -> None:
    if agent not in agents:
        raise UnknownAgentReferenceError(f'{path}: unknown agent {agent!r}')


def validate_agent_names(
    agents: Mapping[str, object],
    values: tuple[str, ...],
    path: str,
    duplicate_error: type[ConfigError],
) -> None:
    seen = set()
    for agent in values:
        if agent in seen:
            raise duplicate_error(f'{path}: duplicate agent {agent!r}')
        seen.add(agent)
    for index, agent in enumerate(values):
        validate_agent_reference(agents, f'{path}[{index}]', agent)


def validate_router_selection(
    config: HuginnConfig,
    base: str,
    *,
    engine: RouterEngine,
    model: str | None,
    allowed: tuple[str, ...],
    thresholds: bool,
    shadow: RouterShadowConfig | None,
) -> None:
    if thresholds and engine != 'decision':
        raise RouterThresholdError(
            f'{base}: min_confidence and min_margin need engine: decision',
        )
    if shadow is not None:
        if engine != 'llm':
            raise RouterShadowError(f'{base}.shadow: only an llm router is shadowed')
        _validate_decision_candidates(config, base, allowed)
        validate_decision_model(config, f'{base}.shadow.model', shadow.model)
    if engine == 'llm':
        ref = resolve_selection(model, config.section(DEFAULTS), f'{base}.model')
        validate_selection(config, f'{base}.model', ref)
        return
    if not model:
        raise MissingModelError(f'{base}.model: decision routing requires a model')
    _validate_decision_candidates(config, base, allowed)
    validate_decision_model(config, f'{base}.model', model)


def _validate_decision_candidates(
    config: HuginnConfig,
    base: str,
    allowed: tuple[str, ...],
) -> None:
    if len(allowed) > MAX_ROUTED_AGENTS:
        raise TooManyRouterCandidatesError(
            f'{base.rsplit(".router", 1)[0]}.agents: decision routing takes at most {MAX_ROUTED_AGENTS} agents',
        )
    if NO_AGENT in config.section(AGENTS).root:
        raise ReservedAgentNameError(
            f'agents.{NO_AGENT}: the name is reserved for "no agent fits"',
        )


def validate_decision_model(config: HuginnConfig, path: str, model: str) -> None:
    ref = parse_model_ref(model, path)
    providers = decision_providers(config)
    if (provider := providers.get(ref.provider or '')) is None:
        raise UnknownProviderReferenceError(
            f'{path}: unknown decision provider {ref.provider!r}',
        )
    if ref.model not in provider.models:
        raise ProviderModelMismatchError(
            f'{path}: not offered by decision provider {ref.provider!r}',
        )


def load_instructions(agent: AgentConfig) -> str:
    if agent.instructions is not None:
        return agent.instructions

    if agent.instructions_file is not None:
        return Path(agent.instructions_file).read_text(encoding='utf-8')

    raise AgentError('agent has neither instructions nor instructions_file')


AGENTS = SectionSpec(
    'agents',
    AgentConfigList,
    required=True,
    describe=_describe_agents,
)

DEFAULTS = SectionSpec('defaults', DefaultsConfig)

PROFILES = SectionSpec('profiles', ProfilesConfig)
