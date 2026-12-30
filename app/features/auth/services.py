from hmac import compare_digest
from typing import override

from app.contracts.auth import ApiClient, ApiMessageTarget, ApiRouting, AuthContract
from app.core.config.registry import HuginnConfig
from app.core.executors import executor_selection
from app.features.agents.config import parse_model_ref
from lib.observability import Logger

from .config import API_KEYS, ApiKeyConfig

type Registered = tuple[tuple[bytes, ApiClient], ...]


def _client(name: str, key: ApiKeyConfig) -> ApiClient:
    ref = (
        None
        if key.router is None or key.router.model is None
        else parse_model_ref(key.router.model)
    )
    shadow = (
        None
        if key.router is None or key.router.shadow is None
        else parse_model_ref(key.router.shadow.model)
    )
    return ApiClient(
        key=name,
        messages=None
        if key.messages is None
        else ApiMessageTarget(
            channel=key.messages.channel,
            chat=key.messages.chat,
            group_members=tuple(key.messages.group_members.items()),
        ),
        agents=frozenset(key.agents),
        agent=key.agent,
        models=key.models,
        routing=(
            None
            if key.router is None
            else ApiRouting(
                fallback=key.router.fallback,
                engine=key.router.engine,
                history_turns=key.router.history_turns,
                model=None if ref is None else ref.model,
                provider=None if ref is None else ref.provider,
                allowed=frozenset(key.agents),
                min_confidence=key.router.min_confidence,
                min_margin=key.router.min_margin,
                shadow_model=None if shadow is None else shadow.model,
                shadow_provider=(None if shadow is None else shadow.provider),
            )
        ),
        denied_tools=frozenset(() if key.tools is None else key.tools.deny),
        run_executors=None
        if key.runs is None
        else '*'
        if key.runs.executors is None
        else frozenset(
            executor_selection(value).executor for value in key.runs.executors
        ),
        run_executor_models=tuple(
            (executor_selection(value).executor, executor_selection(value).model)
            for value in (() if key.runs is None else key.runs.executors or ())
        ),
    )


def _registered(config: HuginnConfig) -> Registered:
    return tuple(
        (key.token.get_secret_value().encode(), _client(name, key))
        for name, key in config.section(API_KEYS).root.items()
    )


class ApiKeyDirectory(AuthContract):
    logger: Logger
    clients: Registered

    def __init__(
        self,
        config: HuginnConfig,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='auth')
        self.clients = _registered(config)

    @override
    def authenticate(self, credential: str) -> ApiClient | None:
        offered = credential.encode()
        found = None

        for token, client in self.clients:
            if compare_digest(token, offered):
                found = client

        if found is None:
            self.logger.info('Rejected an unknown api key')

        return found
