from typing import Annotated

from pydantic import Field

from app.core.config.exceptions import InvalidConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.core.config.types import DurationSeconds
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    parse_model_ref,
    resolve_agent_selection,
    validate_selection,
)
from app.features.assets.config import (
    AssetsConfig,
    MCPAssetSourceConfig,
    asset_settings,
    missing_settings,
)


class WorkflowsConfig(ConfigValue):
    # NOTE: the agents that may run workflows; none turns the feature off
    agents: Annotated[tuple[str, ...], Field()] = ()
    # NOTE: the asset source that holds the files
    source: Annotated[str, Field(min_length=1)] = 'default'
    # NOTE: models a stored subagent may choose in a step besides the parent's own
    models: Annotated[tuple[str, ...], Field()] = ()
    max_steps: Annotated[int, Field(gt=0)] = 10
    max_concurrency: Annotated[int, Field(gt=0)] = 3
    timeout: Annotated[DurationSeconds, Field(ge=60)] = 600.0
    max_output_chars: Annotated[int, Field(ge=1000)] = 20000
    max_llm_calls: Annotated[int, Field(gt=0)] = 40
    max_tool_calls: Annotated[int, Field(gt=0)] = 60
    max_tokens: Annotated[int, Field(gt=0)] = 400000
    # NOTE: per model call, and only for an agent that sets no limit of its own
    max_completion_tokens: Annotated[int, Field(gt=0)] = 16384


def _validate_source(assets: AssetsConfig, name: str) -> None:
    source = assets.sources.get(name)
    if source is None:
        raise InvalidConfigError(f'workflows.source: unknown asset source {name!r}')
    if isinstance(source, MCPAssetSourceConfig) and (
        missing := missing_settings(source, 'workflow')
    ):
        raise InvalidConfigError(
            f'workflows.source: assets.sources.{name} is missing {", ".join(missing)}',
        )


def _validate_workflows(config: HuginnConfig) -> None:
    section = config.section(WORKFLOWS)
    agents = config.section(AGENTS).root
    if section.agents:
        _validate_source(asset_settings(config), section.source)
    for index, name in enumerate(section.agents):
        path = f'workflows.agents[{index}]'
        agent = agents.get(name)
        if agent is None:
            raise InvalidConfigError(f'{path}: unknown agent {name!r}')
        if 'subagents' not in agent.assets and not agent.subagents.definitions:
            raise InvalidConfigError(f'{path}: agent {name!r} has no subagents')
        # NOTE: steps never run on an executor, so the agent needs an API model
        ref = resolve_agent_selection(agent, config.section(DEFAULTS), path)
        validate_selection(config, path, ref)
    for index, model in enumerate(section.models):
        path = f'workflows.models[{index}]'
        validate_selection(config, path, parse_model_ref(model, path))


def _describe_workflows(config: HuginnConfig) -> list[str]:
    section = config.section(WORKFLOWS)
    if not section.agents:
        return []
    return [
        (
            f'workflows: agents={",".join(section.agents)} '
            f'source={section.source} '
            f'max_steps={section.max_steps} '
            f'max_concurrency={section.max_concurrency} '
            f'timeout={int(section.timeout)}s '
            f'max_llm_calls={section.max_llm_calls} '
            f'max_tool_calls={section.max_tool_calls} '
            f'max_tokens={section.max_tokens}'
        ),
    ]


WORKFLOWS = SectionSpec(
    'workflows',
    WorkflowsConfig,
    describe=_describe_workflows,
    validate=_validate_workflows,
)
