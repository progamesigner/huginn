from collections.abc import Iterator
from typing import Annotated

from pydantic import BaseModel, Field, RootModel, SecretStr

from app.core.config.exceptions import InvalidConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.core.executors import ExecutorChoices
from app.features.agents.config import (
    AGENTS,
    RouterConfig,
    parse_model_ref,
    validate_router_selection,
    validate_selection,
)
from app.features.agents.exceptions import (
    UnknownAgentReferenceError,
)
from app.features.channels.config import CHANNELS

from .exceptions import (
    ConflictingApiKeyAgentError,
    DuplicateApiKeyAgentError,
    DuplicateApiKeyTokenError,
    EmptyApiKeyTokenError,
    MissingApiKeyAgentsError,
    UnknownApiKeyChannelError,
)


class ApiKeyToolsConfig(ConfigValue):
    deny: Annotated[tuple[str, ...], Field()] = ()


class ApiKeyRunsConfig(ConfigValue):
    executors: Annotated[ExecutorChoices | None, Field()] = None


class ApiKeyMessagesConfig(ConfigValue):
    channel: Annotated[str, Field(min_length=1)]
    chat: Annotated[str, Field(min_length=1)]
    group_members: Annotated[
        dict[
            Annotated[str, Field(pattern=r'\S', max_length=256)],
            Annotated[int, Field(strict=True, gt=0)],
        ],
        Field(min_length=1, default_factory=dict),
    ]


class ApiKeyConfig(ConfigValue):
    messages: Annotated[ApiKeyMessagesConfig | None, Field()] = None
    token: Annotated[SecretStr, Field()]
    agents: Annotated[tuple[str, ...], Field()] = ()
    agent: Annotated[str | None, Field()] = None
    router: Annotated[RouterConfig | None, Field()] = None
    tools: Annotated[ApiKeyToolsConfig | None, Field()] = None
    models: Annotated[tuple[str, ...], Field()] = ()
    runs: Annotated[ApiKeyRunsConfig | None, Field()] = None


class ApiKeyConfigList(RootModel[dict[str, ApiKeyConfig]]):
    pass


def _describe_api_keys(config: HuginnConfig) -> list[str]:
    keys = config.section(API_KEYS).root
    if not keys:
        return []

    entries = ', '.join(
        f'{name} ({", ".join(key.agents)})' for name, key in sorted(keys.items())
    )
    return [f'api_keys: {entries}']


def _validate_agent_reference(config: HuginnConfig, path: str, agent: str) -> None:
    if agent not in config.section(AGENTS).root:
        raise UnknownAgentReferenceError(f'{path}: unknown agent {agent!r}')


def _duplicate_name(values: tuple[str, ...]) -> str | None:
    seen = set()
    for value in values:
        if value in seen:
            return value
        seen.add(value)
    return None


def _validate_agent_names(
    config: HuginnConfig,
    values: tuple[str, ...],
    path: str,
) -> None:
    if (duplicate := _duplicate_name(values)) is not None:
        raise DuplicateApiKeyAgentError(f'{path}: duplicate agent {duplicate!r}')
    for index, agent_name in enumerate(values):
        _validate_agent_reference(config, f'{path}[{index}]', agent_name)


def _validate_api_keys(config: HuginnConfig) -> None:
    tokens = {}

    for name, key in config.section(API_KEYS).root.items():
        base = f'api_keys.{name}'
        if (
            key.messages is not None
            and key.messages.channel not in config.section(CHANNELS).root
        ):
            raise UnknownApiKeyChannelError(
                f'{base}.messages.channel: unknown channel {key.messages.channel!r}',
            )
        if key.messages:
            channel = config.section(CHANNELS).root[key.messages.channel]
            chat = key.messages.chat
            dynamic_group = channel.dynamic_groups and chat.startswith('-')
            if dynamic_group and not key.messages.group_members:
                raise InvalidConfigError(
                    f'{base}.messages.group_members is required for a dynamic Telegram group',
                )
            if key.messages.group_members and not (
                dynamic_group
                and chat[1:].isascii()
                and chat[1:].isdecimal()
                and chat[1] != '0'
            ):
                raise InvalidConfigError(
                    f'{base}.messages.group_members requires a dynamic Telegram group',
                )
        if not key.token.get_secret_value():
            raise EmptyApiKeyTokenError(f'{base}.token: must not be empty')

        owner = tokens.setdefault(key.token.get_secret_value(), name)
        if owner != name:
            raise DuplicateApiKeyTokenError(
                f'{base}.token: duplicates api_keys.{owner}',
            )

        if not key.agents:
            raise MissingApiKeyAgentsError(
                f'{base}.agents: at least one agent is required',
            )
        _validate_agent_names(config, key.agents, f'{base}.agents')

        for index, model in enumerate(key.models):
            path = f'{base}.models[{index}]'
            validate_selection(config, path, parse_model_ref(model, path))

        if key.agent is not None and key.router is not None:
            raise ConflictingApiKeyAgentError(
                f'{base}: agent and router cannot both be configured',
            )
        if key.agent is not None:
            _validate_allowed(key, base, 'agent', key.agent)
        if key.router is not None:
            router = f'{base}.router'
            _validate_allowed(key, base, 'router.fallback', key.router.fallback)
            validate_router_selection(
                config,
                router,
                engine=key.router.engine,
                model=key.router.model,
                allowed=key.agents,
                thresholds=key.router.has_thresholds,
                shadow=key.router.shadow,
            )


def _validate_allowed(
    key: ApiKeyConfig,
    base: str,
    path: str,
    agent: str | None,
) -> None:
    if agent is not None and agent not in key.agents:
        raise UnknownAgentReferenceError(
            f'{base}.{path}: {agent!r} is not in {base}.agents',
        )


def build_sections() -> Iterator[SectionSpec[BaseModel]]:
    yield API_KEYS


API_KEYS = SectionSpec(
    'api_keys',
    ApiKeyConfigList,
    describe=_describe_api_keys,
    validate=_validate_api_keys,
)
