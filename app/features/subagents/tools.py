import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Annotated, override
from uuid import uuid4

from pydantic import Field, JsonValue, ValidationError
from structlog.contextvars import bound_contextvars

from app.features.agents.config import AgentConfig, SubagentDefinitionConfig
from app.features.agents.contracts import (
    DelegationTool,
    ExecutionAccess,
    SubagentDefinition,
    SubagentServiceContract,
    SubagentStream,
    ToolHarvest,
    ToolOutput,
    ToolParams,
    ToolResult,
    ToolSource,
)
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import (
    ApprovalUnavailableError,
    DelegationError,
)
from app.features.assets.config import AssetsConfig
from app.features.assets.contracts import AssetsServiceContract
from lib.observability import Logger


def vault_definition(
    front: Mapping[str, JsonValue],
    body: str,
) -> SubagentDefinitionConfig:
    if set(front) & {
        'provider',
        'budget',
        'mcp',
        'max_iterations',
        'max_completion_tokens',
        'turn_timeout',
    }:
        raise ValueError('vault definitions cannot set execution limits')
    selected = {
        key: value
        for key, value in front.items()
        if key in {'description', 'model', 'tools'}
    }
    return SubagentDefinitionConfig.model_validate_json(
        json.dumps({**selected, 'instructions': body}),
    )


class AgentParams(ToolParams):
    name: Annotated[str, Field(min_length=1)]
    task: Annotated[str, Field(min_length=1)]


class StepParams(AgentParams):
    tools: tuple[str, ...] = ()


class SubagentTool(DelegationTool[AgentParams]):
    name = 'agent'
    params = AgentParams

    def __init__(
        self,
        agent: AgentConfig,
        assets: AssetsServiceContract,
        settings: AssetsConfig,
        runner: SubagentServiceContract,
        names: tuple[str, ...],
        descriptions: tuple[str, ...],
        *,
        logger: Logger,
    ) -> None:
        self.agent = agent
        self.assets = assets
        self.settings = settings
        self.runner = runner
        self.names = frozenset(names)
        self.description = (
            'Delegate a self-contained task. Only the final text and any produced files return; provide all needed context. Available:\n'
            + '\n'.join(descriptions)
        )
        self.logger = logger.bind(component='subagents')
        self.snapshots = dict[str, SubagentDefinition]()

    @override
    async def snapshot(self, names: Sequence[str]) -> Mapping[str, SubagentDefinition]:
        context = ExecutionAccess.current()
        self.params = StepParams
        for name in names:
            if context is None or not self._allowed(name):
                continue
            try:
                definition = await self._load(name, context.scope)
            except Exception:
                self.logger.exception('Could not read subagent %s', name)
                continue
            if definition is not None:
                self.snapshots[name] = definition
        return self.snapshots

    def _allowed(self, name: str) -> bool:
        allow = self.agent.subagents.allow
        return name in self.names and (not allow or name in allow)

    @override
    async def run(self, params: AgentParams) -> ToolOutput:
        stream = SubagentStream()
        try:
            text = await self._delegate(params, stream)
        except DelegationError as error:
            if isinstance(params, StepParams):
                raise DelegationError(str(error), tuple(stream.artifacts)) from error
            text = str(error)
        # Files a child produced are delivered even when its answer is incomplete.
        return (
            ToolResult(text=text, artifacts=tuple(stream.artifacts))
            if stream.artifacts
            else text
        )

    async def _delegate(self, params: AgentParams, stream: SubagentStream) -> str:
        context = ExecutionAccess.current()
        if (
            context is None
            or context.depth
            or (
                'subagents' not in self.agent.assets
                and not self.agent.subagents.definitions
            )
        ):
            raise DelegationError(
                'delegation denied: no parent execution or depth limit reached',
            )
        if not self._allowed(params.name):
            raise DelegationError(f'unknown or disallowed subagent {params.name!r}')
        started = asyncio.get_running_loop().time()
        execution_id = uuid4().hex
        with bound_contextvars(subagent=params.name, subagent_execution=execution_id):
            status = 'failed'
            try:
                deadline = context.deadline - context.budget.min_iteration_budget
                async with asyncio.timeout_at(deadline), context.semaphore:
                    # Waiting and fetching the body both spend the parent's time.
                    definition = (
                        replace(self.snapshots[params.name], tools=params.tools)
                        if isinstance(params, StepParams)
                        else await self._load(params.name, context.scope)
                    )
                    if definition is None:
                        raise DelegationError(
                            'subagent no longer available; refresh the inventory',
                        )
                    result = await self.runner.execute(
                        definition,
                        params.task,
                        context,
                        stream,
                    )
                    status = result.ending
                    if not result.completed:
                        raise DelegationError(
                            f'subagent {result.ending}; no final answer returned',
                        )
                    return result.text
            except ExceptionGroup as group:
                if (refused := group.subgroup(ApprovalUnavailableError)) is None:
                    raise
                error = refused.exceptions[0]
                while isinstance(error, ExceptionGroup):
                    error = error.exceptions[0]
                raise DelegationError(str(error)) from group
            except TimeoutError as error:
                status = 'timeout'
                raise DelegationError(
                    'subagent timed out before the parent answer deadline',
                ) from error
            except asyncio.CancelledError:
                status = 'cancelled'
                raise
            except (ValueError, ValidationError) as error:
                raise DelegationError(
                    'subagent definition or budget is invalid; delegation refused',
                ) from error
            finally:
                self.logger.info(
                    'Subagent finished status=%s duration=%.3fs',
                    status,
                    asyncio.get_running_loop().time() - started,
                )

    async def _load(self, name: str, scope: TurnScope) -> SubagentDefinition | None:
        setting = self.agent.subagents
        config = setting.definitions.get(name)
        source = 'config'
        if config is None:
            source = setting.source or 'default'
            binding = self.settings.binding(source, scope)
            if binding is None:
                return None
            asset = await self.assets.load(source, 'subagent', name, binding)
            if asset is None:
                return None
            config = vault_definition(asset.meta.frontmatter, asset.body)
        self.logger.info('Selected subagent name=%s source=%s', name, source)
        return SubagentDefinition(
            name=name,
            source=source,
            instructions=config.instructions,
            model=config.model,
            tools=config.tools,
            max_iterations=config.max_iterations,
            max_completion_tokens=config.max_completion_tokens,
            turn_timeout=config.turn_timeout,
            configured=name in setting.definitions,
        )


class SubagentToolSource(ToolSource):
    def __init__(
        self,
        assets: AssetsServiceContract,
        settings: AssetsConfig,
        runner: SubagentServiceContract,
        *,
        logger: Logger,
    ) -> None:
        self.assets = assets
        self.settings = settings
        self.runner = runner
        self.logger = logger

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        context = ExecutionAccess.current()
        if ('subagents' not in agent.assets and not agent.subagents.definitions) or (
            context is not None and context.depth
        ):
            return ToolHarvest()
        setting = agent.subagents
        descriptions = {
            name: entry.description for name, entry in setting.definitions.items()
        }
        source = setting.source or 'default'
        if 'subagents' in agent.assets and source in self.settings.sources:
            binding = self.settings.binding(source, scope)
            if binding is not None:
                for meta in await self.assets.inventory(source, 'subagent', binding):
                    try:
                        description = vault_definition(
                            meta.frontmatter,
                            'inventory',
                        ).description
                    except ValueError:
                        self.logger.warning(
                            'Skipping invalid subagent metadata at %s',
                            meta.path,
                        )
                        continue
                    if meta.name in descriptions:
                        self.logger.warning(
                            'Config subagent overrides source=%s name=%s in current scope',
                            source,
                            meta.name,
                        )
                    else:
                        descriptions[meta.name] = description
        names = tuple(
            sorted(
                name
                for name in descriptions
                if not setting.allow or name in setting.allow
            ),
        )
        tool = SubagentTool(
            agent,
            self.assets,
            self.settings,
            self.runner,
            names,
            tuple(f'{name}: {descriptions[name]}' for name in names),
            logger=self.logger,
        )
        return ToolHarvest(tools=((tool.name, tool),))
