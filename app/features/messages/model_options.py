from app.contracts.auth import ApiClient
from app.core.config.llm import parse_model_ref
from app.core.config.providers import llm_providers
from app.core.config.registry import HuginnConfig
from app.core.exceptions import ForbiddenAgentError, ForbiddenTargetError
from app.core.schema import AppResponse
from app.features.agents.config import AGENTS, DEFAULTS, AgentConfig
from app.features.agents.entities import TurnRequest
from lib.llm import Effort
from lib.llm.catalog import supported_efforts

from .exceptions import InvalidModelOptionsError


class ModelChoice(AppResponse):
    id: str
    efforts: tuple[str, ...]


class ModelDefaults(AppResponse):
    model: str | None
    effort: Effort | None
    efforts: tuple[str, ...]


class ModelOptions(AppResponse):
    data: tuple[ModelChoice, ...]
    defaults: ModelDefaults


def _efforts(config: HuginnConfig, model: str) -> tuple[str, ...]:
    ref = parse_model_ref(model)
    provider = llm_providers(config)[ref.provider or '']
    return supported_efforts(provider.adapter, ref.model)


def _defaults(config: HuginnConfig, agent: AgentConfig) -> ModelDefaults:
    entries = agent.use or (config.section(DEFAULTS).model,)
    first = entries[0]
    levels = _efforts(config, first) if isinstance(first, str) else ()
    for entry in entries[1:]:
        if not isinstance(entry, str):
            levels = ()
            break
        allowed = _efforts(config, entry)
        levels = tuple(level for level in levels if level in allowed)
    return ModelDefaults(
        model=first if isinstance(first, str) else None,
        effort=agent.effort,
        efforts=levels,
    )


def model_options(config: HuginnConfig, client: ApiClient, agent: str) -> ModelOptions:
    if client.run_executors is None:
        raise ForbiddenTargetError('This credential may not request an agent response')
    if agent not in client.agents:
        raise ForbiddenAgentError('API key may not target this agent')
    defaults = _defaults(config, config.section(AGENTS).root[agent])
    return ModelOptions(
        data=tuple(
            ModelChoice(id=model, efforts=_efforts(config, model))
            for model in dict.fromkeys(client.models)
        ),
        defaults=defaults,
    )


def validate_options(config: HuginnConfig, name: str, request: TurnRequest) -> None:
    if request.workflow is not None:
        raise InvalidModelOptionsError('Workflows cannot override model or effort')
    agent = config.section(AGENTS).root[name]
    effort = request.effort or agent.effort
    if effort is None:
        return
    levels = (
        _efforts(config, request.model)
        if request.model is not None
        else _defaults(config, agent).efforts
    )
    if effort not in levels:
        raise InvalidModelOptionsError(
            'This reply does not support the selected effort',
        )
