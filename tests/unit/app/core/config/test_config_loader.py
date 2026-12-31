import json
from pathlib import Path
from typing import Annotated, Literal, override

import pytest
from pydantic import Field, HttpUrl, JsonValue, SecretStr, ValidationError

from app.core.config.exceptions import (
    InvalidConfigError,
    InvalidValueReferenceError,
    MissingConfigFileError,
    MissingEnvironmentVariableError,
    MissingSectionError,
    UnknownSectionError,
)
from app.core.config.llm import ProviderConfig
from app.core.config.loader import (
    _interpolate,
    _resolve_references,
    _resolve_value_from,
    load_config,
)
from app.core.config.providers import PROVIDERS, ProviderConfigList
from app.core.config.registry import HuginnConfig, SectionRegistry, SectionSpec
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    AgentConfig,
    AgentConfigList,
    DefaultsConfig,
    MCPRef,
    RouterConfig,
    ToolRef,
    _validate_agents,
    resolve_selection,
)
from app.features.agents.config import build_sections as build_agent_sections
from app.features.agents.contracts import ToolOutput, ToolParams, TypedTool
from app.features.agents.exceptions import (
    AmbiguousInstructionsError,
    MissingModelError,
    ProviderModelMismatchError,
    UnknownAgentReferenceError,
    UnknownProviderReferenceError,
)
from app.features.channels.config import (
    CHANNELS,
    ChannelConfigList,
    _validate_channels,
)
from app.features.channels.config import build_sections as build_channel_sections
from app.features.channels.exceptions import (
    ConflictingChannelAgentError,
    DuplicateChannelAgentError,
    DuplicateChannelSecretError,
    IncompleteChannelRoutingError,
)
from app.features.channels.registry import ChannelKind, ChannelRegistry
from app.features.channels.telegram.config import TelegramChannelConfig
from app.features.mcp.config import (
    MCP_SERVERS,
    MCPServerConfig,
    MCPServerConfigList,
    _validate_agent_mcp_refs,
)
from app.features.mcp.exceptions import UnknownMCPServerReferenceError
from app.features.tools.config import (
    TOOLS,
    ToolConfig,
    ToolConfigList,
    _validate_agent_tool_refs,
    _validate_tools,
)
from app.features.tools.config import build_sections as build_tool_sections
from app.features.tools.document.config import DocumentToolConfig
from app.features.tools.document.tool import ReadDocumentTool
from app.features.tools.exceptions import (
    UnknownToolKindError,
    UnknownToolReferenceError,
)
from app.features.tools.registry import ToolKind, ToolRegistry
from app.features.tools.websearch.config import WebSearchToolConfig
from lib.llm import ModelRef


class SearchParams(ToolParams):
    query: Annotated[str, Field()]
    max_results: Annotated[int, Field()] = 5


class WebSearchTool(TypedTool[SearchParams]):
    name = 'websearch'
    description = 'Fake tool for config loader tests'
    params = SearchParams

    @override
    async def run(self, params: SearchParams) -> ToolOutput:
        return 'ok'


class FakeParams(ToolParams):
    pass


class FakeTool(TypedTool[FakeParams]):
    name = 'faketool'
    description = 'Fake tool kind that lives outside features/tools/config.py'
    params = FakeParams

    @override
    async def run(self, params: FakeParams) -> ToolOutput:
        return 'ok'


class FakeToolConfig(ToolConfig):
    kind: Annotated[Literal['faketool'], Field()]
    setting: Annotated[str, Field()] = 'default'


def build_tool_registry() -> ToolRegistry:
    registry = ToolRegistry(
        [
            ToolKind(WebSearchTool, WebSearchToolConfig),
            ToolKind(ReadDocumentTool, DocumentToolConfig),
        ],
    )
    return registry


def build_channel_registry() -> ChannelRegistry:
    registry = ChannelRegistry(
        [
            ChannelKind('telegram', TelegramChannelConfig),
        ],
    )
    return registry


def build_section_registry(tools: ToolRegistry | None = None) -> SectionRegistry:
    tool_registry = tools or build_tool_registry()
    channel_registry = build_channel_registry()
    return SectionRegistry(
        [
            *build_tool_sections(lambda: tool_registry),
            *build_agent_sections(),
            *build_channel_sections(lambda: channel_registry),
            MCP_SERVERS,
            PROVIDERS,
        ],
    )


def build_agent(**overrides: object) -> AgentConfig:
    fields = {
        'description': 'General-purpose research agent',
        'instructions': 'You are scout.',
    }
    if 'model' in overrides:
        model = overrides.pop('model')
        overrides['use'] = None if model is None else (model,)
    return AgentConfig.model_validate(fields | overrides)


def websearch_config() -> WebSearchToolConfig:
    return WebSearchToolConfig(kind='websearch', api_key=SecretStr('felo-key'))


def telegram_channel(**overrides: object) -> TelegramChannelConfig:
    fields = {
        'kind': 'telegram',
        'token': SecretStr('telegram-token'),
        'secret_token': SecretStr('telegram-secret'),
    }
    return TelegramChannelConfig.model_validate(fields | overrides)


def build_app_config(
    agents: dict[str, AgentConfig] | None = None,
    tools: dict[str, WebSearchToolConfig] | None = None,
    mcp_servers: dict[str, MCPServerConfig] | None = None,
    channels: ChannelConfigList | None = None,
    defaults: DefaultsConfig | None = None,
    providers: dict[str, ProviderConfig] | None = None,
) -> HuginnConfig:
    return HuginnConfig(
        {
            'agents': AgentConfigList(agents or {}),
            'tools': ToolConfigList(tools or {}),
            'mcp_servers': MCPServerConfigList(mcp_servers or {}),
            'channels': channels or ChannelConfigList({}),
            'defaults': defaults or DefaultsConfig(model='openai/test-model'),
            'providers': ProviderConfigList(
                providers
                if providers is not None
                else {
                    'openai': ProviderConfig(
                        adapter='openai',
                        api_key=SecretStr('key'),
                        models=('test-model',),
                    ),
                    'anthropic': ProviderConfig(
                        adapter='anthropic',
                        api_key=SecretStr('key'),
                        models=('claude-sonnet-5',),
                    ),
                },
            ),
        },
    )


# Tests for _interpolate()


def test_interpolate_substitutes_known_env_var() -> None:
    assert (
        _interpolate(
            'model: ${AGENT_MODEL}',
            'defaults.model',
            {'AGENT_MODEL': 'claude-sonnet-5'},
        )
        == 'model: claude-sonnet-5'
    )


def test_interpolate_raises_for_missing_env_var() -> None:
    with pytest.raises(
        MissingEnvironmentVariableError,
        match=r'defaults\.model.*MISSING_VAR',
    ):
        _interpolate('${MISSING_VAR}', 'defaults.model', {})


# Tests for _resolve_value_from()


def test_resolve_value_from_env_succeeds() -> None:
    resolved = _resolve_value_from(
        {'env': 'MEMORY_MCP_TOKEN'},
        'mcp_servers.memory.auth',
        {'MEMORY_MCP_TOKEN': 'secret-token'},
    )

    assert resolved == 'secret-token'


def test_resolve_value_from_env_missing_raises() -> None:
    with pytest.raises(
        MissingEnvironmentVariableError,
        match=r'mcp_servers\.memory\.auth.*MEMORY_MCP_TOKEN',
    ):
        _resolve_value_from({'env': 'MEMORY_MCP_TOKEN'}, 'mcp_servers.memory.auth', {})


def test_resolve_value_from_file_succeeds(tmp_path: Path) -> None:
    secret_file = tmp_path / 'felo.token'
    secret_file.write_text('felo-secret\n')

    resolved = _resolve_value_from(
        {'file': str(secret_file)},
        'tools.websearch.api_key',
        {},
    )

    assert resolved == 'felo-secret'


def test_resolve_value_from_file_missing_raises(tmp_path: Path) -> None:
    missing_file = tmp_path / 'missing.token'

    with pytest.raises(MissingConfigFileError, match=r'tools\.websearch\.api_key'):
        _resolve_value_from({'file': str(missing_file)}, 'tools.websearch.api_key', {})


def test_resolve_value_from_rejects_both_env_and_file() -> None:
    with pytest.raises(InvalidValueReferenceError):
        _resolve_value_from({'env': 'A', 'file': 'b'}, 'mcp_servers.memory.auth', {})


def test_resolve_value_from_rejects_unknown_shape() -> None:
    with pytest.raises(InvalidValueReferenceError):
        _resolve_value_from({'bogus': 'A'}, 'mcp_servers.memory.auth', {})


# Tests for _resolve_references()


def test_resolve_references_walks_nested_structure() -> None:
    raw = dict[str, JsonValue](
        {
            'defaults': {'model': '${AGENT_MODEL}'},
            'tools': {
                'websearch': {
                    'kind': 'websearch',
                    'api_key': {'value_from': {'env': 'FELO_API_KEY'}},
                },
            },
            'agents': {
                'scout': {'tools': [{'name': 'websearch'}]},
            },
        },
    )

    resolved = _resolve_references(
        raw,
        environment={
            'FELO_API_KEY': 'felo-secret',
            'AGENT_MODEL': 'claude-sonnet-5',
        },
    )

    assert resolved == {
        'defaults': {'model': 'claude-sonnet-5'},
        'tools': {
            'websearch': {
                'kind': 'websearch',
                'api_key': 'felo-secret',
            },
        },
        'agents': {
            'scout': {'tools': [{'name': 'websearch'}]},
        },
    }


def test_resolve_references_reports_field_path_for_missing_env() -> None:
    raw = dict[str, JsonValue](
        {
            'tools': {
                'websearch': {'api_key': {'value_from': {'env': 'FELO_API_KEY'}}},
            },
        },
    )

    with pytest.raises(
        MissingEnvironmentVariableError,
        match=r'tools\.websearch\.api_key',
    ):
        _resolve_references(raw, environment={})


# Tests for load_config()


def test_load_config_raises_for_missing_file(tmp_path: Path) -> None:
    with pytest.raises(MissingConfigFileError):
        load_config(tmp_path / 'missing.yaml', build_section_registry())


def test_load_config_requires_agents_section(tmp_path: Path) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text('version: 2\ndefaults: {}\n')

    with pytest.raises(MissingSectionError, match='agents'):
        load_config(config_file, build_section_registry())


def test_load_config_parses_read_document_tool(tmp_path: Path) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'providers:\n'
        '  openai:\n'
        '    adapter: openai\n'
        '    api_key: test\n'
        '    models: [test-model]\n'
        'defaults:\n'
        '  model: openai/test-model\n'
        'agents:\n'
        '  scout:\n'
        '    description: Test agent\n'
        '    instructions: Answer clearly.\n'
        '    tools: [{name: read_document}]\n'
        'tools:\n'
        '  read_document:\n'
        '    kind: read_document\n',
    )

    config = load_config(config_file, build_section_registry())

    assert isinstance(config.section(TOOLS).root['read_document'], DocumentToolConfig)


def test_load_config_rejects_unknown_section(tmp_path: Path) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text('version: 2\nagents: {}\nbogus: {}\n')

    with pytest.raises(UnknownSectionError, match='bogus'):
        load_config(config_file, build_section_registry())


def test_load_config_defaults_optional_sections(tmp_path: Path) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'providers:\n'
        '  openai:\n'
        '    adapter: openai\n'
        '    api_key: test\n'
        '    models: [test-model]\n'
        'agents:\n'
        '  scout:\n'
        '    description: x\n'
        '    instructions: y\n'
        '    use: [openai/test-model]\n',
    )

    config = load_config(config_file, build_section_registry())

    assert config.section(DEFAULTS).model is None
    assert config.section(TOOLS).root == {}
    assert config.section(MCP_SERVERS).root == {}
    assert config.section(CHANNELS).root == {}
    assert 'openai' in config.section(PROVIDERS).root


def test_load_config_resolves_env_and_value_from_then_validates(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'defaults:\n'
        '  model: ${AGENT_MODEL}\n'
        'tools:\n'
        '  websearch:\n'
        '    kind: websearch\n'
        '    api_key:\n'
        '      value_from: {env: FELO_API_KEY}\n'
        'providers:\n'
        '  openai:\n'
        '    adapter: openai\n'
        '    api_key:\n'
        '      value_from: {env: OPENAI_API_KEY}\n'
        '    models: [gpt-5-mini, claude-sonnet-5]\n'
        'mcp_servers:\n'
        '  memory:\n'
        '    transport: http\n'
        '    url: https://memory.example.internal/mcp\n'
        '    auth:\n'
        '      value_from: {env: MEMORY_MCP_TOKEN}\n'
        'agents:\n'
        '  scout:\n'
        '    description: General-purpose research agent\n'
        '    instructions: You speak for ${AGENT_MODEL}.\n'
        '    tools: [{name: websearch, params: {max_results: 5}}]\n'
        '    mcp: {memory: [recall_memory_notes]}\n'
        'channels:\n'
        '  support_bot:\n'
        '    kind: telegram\n'
        '    token: ${TELEGRAM_BOT_TOKEN}\n'
        '    secret_token: ${TELEGRAM_WEBHOOK_SECRET}\n'
        '    agents: [scout]\n'
        '    router: {fallback: scout}\n',
    )

    config = load_config(
        config_file,
        build_section_registry(),
        {
            'FELO_API_KEY': 'felo-secret',
            'OPENAI_API_KEY': 'openai-secret',
            'MEMORY_MCP_TOKEN': 'secret-token',
            'AGENT_MODEL': 'openai/claude-sonnet-5',
            'TELEGRAM_BOT_TOKEN': 'telegram-token',
            'TELEGRAM_WEBHOOK_SECRET': 'telegram-secret',
        },
    )

    agents = config.section(AGENTS).root
    tools = config.section(TOOLS).root
    channels = config.section(CHANNELS)
    providers = config.section(PROVIDERS).root

    websearch = tools['websearch']
    assert isinstance(websearch, WebSearchToolConfig)

    assert config.section(DEFAULTS).model == 'openai/claude-sonnet-5'
    assert websearch.api_key.get_secret_value() == 'felo-secret'
    assert agents['scout'].instructions == 'You speak for openai/claude-sonnet-5.'
    router = channels.root['support_bot'].router
    assert router is not None
    assert config.section(CHANNELS).root['support_bot'].agents == ('scout',)
    assert providers['openai'].api_key.get_secret_value() == 'openai-secret'


def test_new_tool_kind_parses_and_schemas_without_touching_config_module(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(
        [
            ToolKind(WebSearchTool, WebSearchToolConfig),
            ToolKind(FakeTool, FakeToolConfig),
        ],
    )
    section_registry = build_section_registry(registry)

    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'providers:\n'
        '  openai:\n'
        '    adapter: openai\n'
        '    api_key: test\n'
        '    models: [test-model]\n'
        'tools:\n'
        '  custom:\n'
        '    kind: faketool\n'
        '    setting: hi\n'
        'agents:\n'
        '  scout:\n'
        '    description: x\n'
        '    instructions: y\n'
        '    use: [openai/test-model]\n'
        '    tools: [{name: custom}]\n',
    )

    config = load_config(config_file, section_registry)

    custom = config.section(TOOLS).root['custom']
    assert custom.kind == 'faketool'
    assert isinstance(custom, FakeToolConfig)
    assert 'faketool' in json.dumps(section_registry.schema())


def test_configless_tool_kind_parses_as_base_tool_config(tmp_path: Path) -> None:
    registry = ToolRegistry(
        [
            ToolKind(WebSearchTool, WebSearchToolConfig),
            ToolKind(FakeTool),
        ],
    )
    section_registry = build_section_registry(registry)

    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'providers:\n'
        '  openai:\n'
        '    adapter: openai\n'
        '    api_key: test\n'
        '    models: [test-model]\n'
        'tools:\n'
        '  custom:\n'
        '    kind: faketool\n'
        'agents:\n'
        '  scout:\n'
        '    description: x\n'
        '    instructions: y\n'
        '    use: [openai/test-model]\n'
        '    tools: [{name: custom}]\n',
    )

    config = load_config(config_file, section_registry)

    custom = config.section(TOOLS).root['custom']
    assert type(custom) is ToolConfig
    assert custom.kind == 'faketool'


def test_unknown_tool_kind_fails_at_parse_listing_registered_tags(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / 'huginn.yaml'
    config_file.write_text(
        'version: 2\n'
        'providers: {openai: {adapter: openai, api_key: test}}\n'
        'tools:\n'
        '  mystery:\n'
        '    kind: bogus\n'
        'agents:\n'
        '  scout:\n'
        '    description: x\n'
        '    instructions: y\n'
        '    use: [openai/test-model]\n',
    )

    with pytest.raises(ValidationError, match=r"'bogus'.*'websearch'"):
        load_config(config_file, build_section_registry())


# SectionSpec.resolved


def test_section_spec_resolves_concrete_model_to_itself() -> None:
    spec = SectionSpec('defaults', DefaultsConfig)

    assert spec.resolved is DefaultsConfig


def test_section_spec_resolves_thunk_lazily_and_once() -> None:
    calls = []

    def thunk() -> type[DefaultsConfig]:
        calls.append(1)
        return DefaultsConfig

    spec = SectionSpec('defaults', DefaultsConfig, thunk=thunk)
    assert calls == []

    assert spec.resolved is DefaultsConfig
    assert spec.resolved is DefaultsConfig
    assert calls == [1]


# Tests for _validate_tools() / _validate_agents() / _validate_channels()


def test_validators_accept_a_fully_consistent_config() -> None:
    config = build_app_config(
        agents={
            'scout': build_agent(
                tools=(ToolRef(name='websearch'),),
                mcp={'memory': MCPRef()},
            ),
        },
        tools={'websearch': websearch_config()},
        mcp_servers={
            'memory': MCPServerConfig(
                transport='http',
                url=HttpUrl('https://memory.example.internal/mcp'),
            ),
        },
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(fallback='scout'),
                ),
            },
        ),
    )

    _validate_tools(config, build_tool_registry())
    _validate_agents(config)
    _validate_channels(config, build_channel_registry())


def test_validate_tools_rejects_unregistered_kind() -> None:
    config = build_app_config(tools={'websearch': websearch_config()})

    with pytest.raises(UnknownToolKindError, match=r'tools\.websearch\.kind'):
        _validate_tools(config, ToolRegistry())


def test_tools_section_rejects_unknown_tool_reference() -> None:
    config = build_app_config(
        agents={'scout': build_agent(tools=(ToolRef(name='nonexistent'),))},
        tools={'websearch': websearch_config()},
    )

    with pytest.raises(
        UnknownToolReferenceError,
        match=r'agents\.scout\.tools\[0\]\.name',
    ):
        _validate_agent_tool_refs(config, build_tool_registry())


def test_mcp_section_rejects_unknown_mcp_server() -> None:
    config = build_app_config(
        agents={'scout': build_agent(mcp={'ghost': MCPRef()})},
    )

    with pytest.raises(
        UnknownMCPServerReferenceError,
        match=r'agents\.scout\.mcp\.ghost',
    ):
        _validate_agent_mcp_refs(config)


def test_validate_agents_requires_exactly_one_instruction_source() -> None:
    both = build_agent(instructions='a', instructions_file='b')
    neither = build_agent(instructions=None)

    with pytest.raises(AmbiguousInstructionsError, match=r'agents\.scout'):
        _validate_agents(build_app_config(agents={'scout': both}))

    with pytest.raises(AmbiguousInstructionsError, match=r'agents\.scout'):
        _validate_agents(build_app_config(agents={'scout': neither}))


def test_resolve_selection_prefers_explicit_over_default() -> None:
    defaults = DefaultsConfig(model='openai/gpt-5-mini')
    assert resolve_selection('bifrost/claude-sonnet-5', defaults) == ModelRef(
        model='claude-sonnet-5',
        provider='bifrost',
    )


def test_resolve_selection_falls_back_to_default() -> None:
    defaults = DefaultsConfig(model='openai/gpt-5-mini')
    assert resolve_selection(None, defaults) == ModelRef(
        model='gpt-5-mini',
        provider='openai',
    )


def test_resolve_selection_raises_when_neither_model_is_set() -> None:
    with pytest.raises(MissingModelError):
        resolve_selection(None, DefaultsConfig())


def test_validate_agents_rejects_an_unknown_provider() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model='ghost/gpt-5-mini')},
    )

    with pytest.raises(UnknownProviderReferenceError, match=r'agents\.scout\.use'):
        _validate_agents(config)


def test_validate_agents_rejects_a_model_the_named_provider_does_not_offer() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model='openai/claude-sonnet-5')},
        providers={
            'openai': ProviderConfig(
                adapter='openai',
                api_key=SecretStr('key'),
                models=('gpt-5-mini',),
            ),
        },
    )

    with pytest.raises(ProviderModelMismatchError, match=r'agents\.scout\.use'):
        _validate_agents(config)


def test_validate_agents_accepts_a_model_the_named_provider_offers() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model='bifrost/claude-sonnet-5')},
        providers={
            'anthropic': ProviderConfig(
                adapter='anthropic',
                api_key=SecretStr('key'),
                models=('claude-sonnet-5',),
            ),
            'bifrost': ProviderConfig(
                adapter='openai',
                api_key=SecretStr('key'),
                models=('claude-sonnet-5',),
            ),
        },
    )

    _validate_agents(config)


def test_validate_agents_rejects_a_bare_model_several_providers_offer() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model='claude-sonnet-5')},
        providers={
            'anthropic': ProviderConfig(
                adapter='anthropic',
                api_key=SecretStr('key'),
                models=('claude-sonnet-5',),
            ),
            'bifrost': ProviderConfig(
                adapter='openai',
                api_key=SecretStr('key'),
                models=('claude-sonnet-5',),
            ),
        },
    )

    with pytest.raises(MissingModelError, match='must be provider/model'):
        _validate_agents(config)


def test_validate_agents_requires_an_effective_model() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model=None)},
        defaults=DefaultsConfig(),
    )

    with pytest.raises(MissingModelError, match=r'agents\.scout\.use'):
        _validate_agents(config)


def test_validate_agents_accepts_agent_model_without_defaults() -> None:
    config = build_app_config(
        agents={'scout': build_agent(model='anthropic/claude-sonnet-5')},
        defaults=DefaultsConfig(),
    )

    _validate_agents(config)


def test_validate_channels_requires_an_effective_router_model() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(fallback='scout'),
                ),
            },
        ),
        defaults=DefaultsConfig(),
    )

    with pytest.raises(MissingModelError, match=r'channels.support_bot\.router\.model'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_requires_a_route() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList({'support_bot': telegram_channel()}),
    )

    with pytest.raises(IncompleteChannelRoutingError, match='exactly one'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_conflicting_routes() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agent='scout',
                    agents=('scout',),
                    router=RouterConfig(fallback='scout'),
                ),
            },
        ),
    )

    with pytest.raises(ConflictingChannelAgentError, match='cannot both'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_duplicate_agent_names() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {'support_bot': telegram_channel(agent='scout', agents=('scout', 'scout'))},
        ),
    )

    with pytest.raises(DuplicateChannelAgentError, match='duplicate agent'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_requires_router_candidates() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    router=RouterConfig(fallback='scout'),
                ),
            },
        ),
    )

    with pytest.raises(IncompleteChannelRoutingError, match=r'agents'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_duplicate_router_candidates() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout', 'scout'),
                    router=RouterConfig(
                        fallback='scout',
                    ),
                ),
            },
        ),
    )

    with pytest.raises(DuplicateChannelAgentError, match='duplicate agent'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_unknown_allowlisted_agent() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {'support_bot': telegram_channel(agent='scout', agents=('scout', 'ghost'))},
        ),
    )

    with pytest.raises(
        UnknownAgentReferenceError,
        match=r'channels\.support_bot\.agents\[1\]',
    ):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_default_outside_allowlist() -> None:
    config = build_app_config(
        agents={'scout': build_agent(), 'concierge': build_agent()},
        channels=ChannelConfigList(
            {'support_bot': telegram_channel(agents=('scout',), agent='concierge')},
        ),
    )

    with pytest.raises(
        UnknownAgentReferenceError,
        match=r'channels\.support_bot\.agent: .+agents',
    ):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_router_candidates_outside_allowlist() -> None:
    config = build_app_config(
        agents={'scout': build_agent(), 'concierge': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(
                        fallback='concierge',
                        model='openai/model',
                    ),
                ),
            },
        ),
    )

    with pytest.raises(UnknownAgentReferenceError, match=r'router.fallback: .+agents'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_router_fallback_outside_allowlist() -> None:
    config = build_app_config(
        agents={'scout': build_agent(), 'concierge': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(
                        fallback='concierge',
                        model='openai/model',
                    ),
                ),
            },
        ),
    )

    with pytest.raises(
        UnknownAgentReferenceError,
        match=r'channels.support_bot.router.fallback: .+agents',
    ):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_unknown_router_fallback() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(fallback='ghost'),
                ),
            },
        ),
    )

    with pytest.raises(UnknownAgentReferenceError, match='fallback'):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_duplicate_secret_token() -> None:
    config = build_app_config(
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(agent='scout'),
                'research_bot': telegram_channel(agent='scout'),
            },
        ),
    )

    with pytest.raises(
        DuplicateChannelSecretError,
        match=r'research_bot\.secret_token',
    ):
        _validate_channels(config, build_channel_registry())


def test_validate_channels_rejects_a_router_without_any_provider_configured() -> None:
    config = build_app_config(
        providers={},
        agents={'scout': build_agent()},
        channels=ChannelConfigList(
            {
                'support_bot': telegram_channel(
                    agents=('scout',),
                    router=RouterConfig(
                        fallback='scout',
                        model='openai/gpt-5-mini',
                    ),
                ),
            },
        ),
    )

    with pytest.raises(UnknownProviderReferenceError, match=r'router\.model'):
        _validate_channels(config, build_channel_registry())


def test_removed_key_hints_apply_to_any_section(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import loader
    from app.core.config.schema import ConfigValue

    monkeypatch.setattr(
        loader,
        'REMOVED_KEYS',
        {'legacy': 'removed; write replacement: {value}'},
        raising=False,
    )
    path = tmp_path / 'config.yaml'
    path.write_text('version: 2\ncustom: {legacy: old}\n')
    with pytest.raises(
        InvalidConfigError,
        match=r'custom\.legacy: removed; write replacement: old',
    ):
        load_config(path, SectionRegistry((SectionSpec('custom', ConfigValue),)))


def test_removed_key_hints_preserve_other_validation_errors(tmp_path: Path) -> None:
    from app.core.config.schema import ConfigValue

    path = tmp_path / 'config.yaml'
    path.write_text('version: 2\ncustom: []\n')
    with pytest.raises(ValidationError, match='ConfigValue'):
        load_config(path, SectionRegistry((SectionSpec('custom', ConfigValue),)))


def test_effort_is_checked_against_fallback_adapters() -> None:
    agent = build_agent(
        use=('openai/test-model', 'anthropic/claude-sonnet-5'),
        effort='minimal',
    )
    with pytest.raises(InvalidConfigError, match=r'use\[1\].*effort'):
        _validate_agents(build_app_config(agents={'scout': agent}))


@pytest.mark.parametrize(
    ('model', 'effort'),
    [
        ('gemini-3-flash', 'max'),
        ('gemini-3-flash', 'none'),
        ('models/gemini-2.5-pro', 'xhigh'),
    ],
)
def test_effort_is_checked_against_the_default_model(model: str, effort: str) -> None:
    config = build_app_config(
        agents={'scout': build_agent(effort=effort)},
        defaults=DefaultsConfig(model=f'google/{model}'),
        providers={
            'google': ProviderConfig(adapter='gemini', api_key=SecretStr('key')),
        },
    )
    with pytest.raises(InvalidConfigError, match='effort'):
        _validate_agents(config)
