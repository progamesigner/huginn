import re

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config.exceptions import ConfigError
from app.core.config.llm import ProviderConfig
from app.core.config.providers import PROVIDERS, ProviderConfigList
from app.core.config.registry import HuginnConfig
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    AgentConfig,
    AgentConfigList,
    DefaultsConfig,
    RouterConfig,
)
from app.features.agents.exceptions import (
    MissingModelError,
    ProviderModelMismatchError,
    UnknownAgentReferenceError,
    UnknownProviderReferenceError,
)
from app.features.auth.config import (
    API_KEYS,
    ApiKeyConfig,
    ApiKeyConfigList,
    ApiKeyToolsConfig,
)
from app.features.auth.exceptions import (
    ConflictingApiKeyAgentError,
    DuplicateApiKeyAgentError,
    DuplicateApiKeyTokenError,
    EmptyApiKeyTokenError,
    MissingApiKeyAgentsError,
)
from app.features.channels.config import CHANNELS, ChannelConfigList


def key(
    credential: str = 'web-key',
    *,
    agents: tuple[str, ...] = ('scout', 'concierge'),
    agent: str | None = None,
    router: RouterConfig | None = None,
    tools: ApiKeyToolsConfig | None = None,
) -> ApiKeyConfig:
    return ApiKeyConfig(
        token=SecretStr(credential),
        agents=agents,
        agent=agent,
        router=router,
        tools=tools,
    )


def make_config(
    keys: dict[str, ApiKeyConfig],
    *,
    agents: tuple[str, ...] = ('scout', 'concierge'),
    model: str | None = 'gpt-5-mini',
    providers: dict[str, ProviderConfig] | None = None,
) -> HuginnConfig:
    return HuginnConfig(
        sections={
            CHANNELS.key: ChannelConfigList({}),
            AGENTS.key: AgentConfigList(
                {name: AgentConfig(description=name) for name in agents},
            ),
            API_KEYS.key: ApiKeyConfigList(keys),
            DEFAULTS.key: DefaultsConfig(model=model),
            PROVIDERS.key: ProviderConfigList(providers or {}),
        },
    )


def validate(config: HuginnConfig) -> None:
    assert API_KEYS.validate is not None

    API_KEYS.validate(config)


def describe(config: HuginnConfig) -> list[str]:
    assert API_KEYS.describe is not None

    return API_KEYS.describe(config)


def test_an_absent_section_leaves_the_api_closed_rather_than_open() -> None:
    # NOTE: the loader validates a missing section from {}, so "no keys configured" has
    # to be a legal state -- one where every request is unauthorized
    config = make_config({})

    validate(config)

    assert config.section(API_KEYS).root == {}


def test_a_key_carries_its_agents_and_optional_knobs() -> None:
    configured = key(
        agent='scout',
        tools=ApiKeyToolsConfig(deny=('dangerous-tool',)),
    )
    config = make_config({'web-frontend': configured})

    validate(config)

    assert configured.agents == ('scout', 'concierge')
    assert configured.agent == 'scout'
    assert configured.router is None
    assert configured.tools == ApiKeyToolsConfig(deny=('dangerous-tool',))


def test_a_router_may_pin_the_provider_that_answers() -> None:
    configured = key(
        router=RouterConfig(
            fallback='concierge',
            model='bifrost/claude-sonnet-5',
        ),
    )
    config = make_config(
        {'web-frontend': configured},
        providers={
            'bifrost': ProviderConfig(
                adapter='openai',
                api_key=SecretStr('key'),
                models=('claude-sonnet-5',),
            ),
        },
    )

    validate(config)


def test_a_router_rejects_an_unknown_provider() -> None:
    configured = key(
        router=RouterConfig(
            fallback='concierge',
            model='ghost/gpt-5-mini',
        ),
    )
    config = make_config({'web-frontend': configured})

    with pytest.raises(
        UnknownProviderReferenceError,
        match=r'api_keys\.web-frontend\.router\.model',
    ):
        validate(config)


def test_a_router_rejects_a_model_the_named_provider_does_not_offer() -> None:
    configured = key(
        router=RouterConfig(
            fallback='concierge',
            model='openai/claude-sonnet-5',
        ),
    )
    config = make_config(
        {'web-frontend': configured},
        providers={
            'openai': ProviderConfig(
                adapter='openai',
                api_key=SecretStr('key'),
                models=('gpt-5-mini',),
            ),
        },
    )

    with pytest.raises(
        ProviderModelMismatchError,
        match=r'api_keys\.web-frontend\.router\.model',
    ):
        validate(config)


def test_a_key_keeps_its_token_out_of_a_dump() -> None:
    keys = ApiKeyConfigList({'web-frontend': key('secret-token')})

    assert 'secret-token' not in keys.model_dump_json()


def test_a_key_requires_a_token() -> None:
    with pytest.raises(ValidationError, match='token'):
        ApiKeyConfig.model_validate_json('{"agents": ["scout"]}')


def test_a_key_rejects_an_unknown_field() -> None:
    with pytest.raises(ValidationError):
        ApiKeyConfig.model_validate_json(
            '{"token": "x", "agents": ["scout"], "bogus": true}',
        )


def test_an_empty_token_is_rejected_at_load() -> None:
    # NOTE: an unset environment variable resolves to '' -- without this check the key
    # would silently authenticate a caller who sent 'Bearer '
    config = make_config({'web-frontend': key('')})

    with pytest.raises(
        EmptyApiKeyTokenError,
        match=re.escape('api_keys.web-frontend.token'),
    ):
        validate(config)


def test_two_keys_may_not_share_a_token() -> None:
    config = make_config(
        {'web-frontend': key('shared'), 'mobile-app': key('shared')},
    )

    with pytest.raises(DuplicateApiKeyTokenError, match='duplicates api_keys'):
        validate(config)


def test_a_key_with_no_agents_is_rejected() -> None:
    config = make_config({'web-frontend': key(agents=())})

    with pytest.raises(MissingApiKeyAgentsError, match='at least one agent'):
        validate(config)


def test_a_key_may_only_name_configured_agents() -> None:
    config = make_config({'web-frontend': key(agents=('scout', 'ghost'))})

    with pytest.raises(UnknownAgentReferenceError, match=re.escape('agents[1]')):
        validate(config)


def test_the_pinned_agent_must_be_in_the_allowed_list() -> None:
    config = make_config(
        {'web-frontend': key(agents=('concierge',), agent='scout')},
    )

    with pytest.raises(UnknownAgentReferenceError, match='is not in'):
        validate(config)


def test_the_router_fallback_must_be_in_the_allowed_list() -> None:
    config = make_config(
        {
            'web-frontend': key(
                agents=('scout',),
                router=RouterConfig(fallback='concierge'),
            ),
        },
    )

    with pytest.raises(UnknownAgentReferenceError, match=re.escape('router.fallback')):
        validate(config)


def test_a_router_without_a_model_anywhere_is_rejected() -> None:
    config = make_config(
        {
            'web-frontend': key(
                router=RouterConfig(
                    fallback='concierge',
                ),
            ),
        },
        model=None,
    )

    with pytest.raises(MissingModelError, match=re.escape('router.model')):
        validate(config)


def test_a_key_cannot_configure_an_agent_and_a_router_together() -> None:
    config = make_config(
        {
            'web-frontend': key(
                agent='scout',
                router=RouterConfig(
                    fallback='concierge',
                ),
            ),
        },
    )

    with pytest.raises(ConflictingApiKeyAgentError, match='cannot both'):
        validate(config)


def test_a_router_requires_at_least_one_candidate() -> None:
    config = make_config(
        {'web-frontend': key(agents=(), router=RouterConfig(fallback='scout'))},
    )

    with pytest.raises(MissingApiKeyAgentsError, match=r'agents'):
        validate(config)


def test_a_key_rejects_duplicate_agent_names() -> None:
    config = make_config(
        {'web-frontend': key(agents=('scout', 'scout'))},
    )

    with pytest.raises(DuplicateApiKeyAgentError, match='duplicate agent'):
        validate(config)


def test_a_router_rejects_duplicate_candidate_names() -> None:
    config = make_config(
        {
            'web-frontend': key(
                agents=('scout', 'scout'),
                router=RouterConfig(
                    fallback='scout',
                ),
            ),
        },
    )

    with pytest.raises(DuplicateApiKeyAgentError, match='duplicate agent'):
        validate(config)


def test_the_description_names_the_key_and_its_agents_but_no_token() -> None:
    config = make_config({'web-frontend': key('secret-token')})

    described = describe(config)

    assert described == ['api_keys: web-frontend (scout, concierge)']
    assert 'secret-token' not in described[0]


def test_the_description_of_an_empty_section_is_silent() -> None:
    assert describe(make_config({})) == []


def test_unknown_bound_message_channel_is_a_startup_error() -> None:
    configured = ApiKeyConfig.model_validate(
        {
            **key().model_dump(),
            'messages': {'channel': 'missing', 'chat': '123'},
        },
    )
    with pytest.raises(ConfigError, match=r'api_keys.web.messages.channel.*missing'):
        validate(make_config({'web': configured}))


@pytest.mark.parametrize('model', ['bare', 'unknown/model', 'gateway/other'])
def test_api_key_models_must_be_valid_chat_models(model: str) -> None:
    provider = ProviderConfig(
        adapter='openai',
        api_key=SecretStr('test'),
        models={'allowed': {}},
    )
    config = make_config(
        {'web': key().model_copy(update={'models': (model,)})},
        providers={'gateway': provider},
    )
    with pytest.raises(ConfigError, match=r'api_keys.web.models\[0\]'):
        validate(config)


@pytest.mark.parametrize('members', [{}, {'reader': True}, {'reader': 0}, {' ': 42}])
def test_group_members_must_map_users_to_telegram_ids(members: dict[str, int]) -> None:
    with pytest.raises(ValidationError, match='group_members'):
        ApiKeyConfig.model_validate(
            {
                **key().model_dump(),
                'messages': {'channel': 'bot', 'chat': '-42', 'group_members': members},
            },
        )


def test_group_members_require_dynamic_enrollment() -> None:
    from app.features.channels.config import ChannelConfig

    configured = ApiKeyConfig.model_validate(
        {
            **key().model_dump(),
            'messages': {
                'channel': 'bot',
                'chat': '-42',
                'group_members': {'reader': 42},
            },
        },
    )
    config = make_config({'web': configured})
    config.section(CHANNELS).root['bot'] = ChannelConfig(kind='telegram')
    with pytest.raises(ConfigError, match='group_members'):
        validate(config)


@pytest.mark.parametrize(
    ('owner', 'chat', 'members', 'allowed'),
    [
        (1, '-42', None, False),
        (1, '-42', {'reader': 42}, True),
        (1, '42', None, True),
        (None, '-42', None, True),
    ],
)
def test_run_keys_require_members_only_for_dynamic_groups(
    owner: int | None,
    chat: str,
    members: dict[str, int] | None,
    allowed: bool,
) -> None:
    from app.features.channels.telegram.config import TelegramChannelConfig

    messages = dict[str, object](channel='bot', chat=chat)
    if members:
        messages['group_members'] = members
    configured = ApiKeyConfig.model_validate(
        {**key().model_dump(), 'messages': messages, 'runs': {'executors': ()}},
    )
    config = make_config({'web': configured})
    config.section(CHANNELS).root['bot'] = TelegramChannelConfig(
        kind='telegram',
        token=SecretStr('bot-token'),
        secret_token=SecretStr('webhook-secret'),
        bot_username='garden_bot',
        agent='scout',
        group_owner=owner,
    )
    if allowed:
        validate(config)
    else:
        with pytest.raises(
            ConfigError,
            match=r'api_keys\.web\.messages\.group_members',
        ):
            validate(config)
