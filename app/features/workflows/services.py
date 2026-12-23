import asyncio
import hashlib
from collections.abc import Iterator, Mapping
from typing import override

from app.contracts.notices import Notice
from app.contracts.workflows import WorkflowBudget, WorkflowStart, WorkflowStep
from app.core.history import ExternalSource, external_content
from app.features.agents.contracts import (
    ExecutionContext,
    SharedBudget,
    SubagentDefinition,
    WorkflowServiceContract,
    WorkflowSteps,
)
from app.features.agents.entities import TurnOutput, TurnScope
from lib.observability import Logger

from .config import WorkflowsConfig
from .contracts import WorkflowCatalogServiceContract, WorkflowSource
from .documents import bind_inputs, parse_workflow, render_task
from .entities import WorkflowMeta
from .exceptions import WorkflowError

_CUT = '\n[output truncated]'


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - len(_CUT)] + _CUT


class WorkflowCatalog(WorkflowCatalogServiceContract):
    def __init__(
        self,
        config: WorkflowsConfig,
        source: WorkflowSource,
    ) -> None:
        self.config = config
        self.source = source

    @override
    def enabled(self, agent: str) -> bool:
        return agent in self.config.agents

    @override
    async def inventory(
        self,
        agent: str,
        scope: TurnScope,
    ) -> tuple[WorkflowMeta, ...]:
        if not self.enabled(agent):
            return ()
        return await self.source.inventory(agent, scope)

    @override
    async def prepare(
        self,
        meta: WorkflowMeta,
        arguments: str,
        source: ExternalSource | None,
    ) -> WorkflowStart | None:
        text = await self.source.load(meta)
        if text is None:
            return None
        workflow = parse_workflow(meta.path, text, self.config.max_steps)
        if workflow.name != meta.name:
            return None
        inputs = bind_inputs(workflow, arguments)
        return WorkflowStart(
            name=workflow.name,
            digest=hashlib.sha256(text.encode()).hexdigest(),
            guidance=workflow.guidance,
            budget=WorkflowBudget(
                llm_calls=self.config.max_llm_calls,
                tool_calls=self.config.max_tool_calls,
                tokens=self.config.max_tokens,
                completion_tokens=self.config.max_completion_tokens,
            ),
            steps=workflow.steps,
            inputs={
                name: external_content(source, value) if source and value else value
                for name, value in inputs.items()
            },
        )


class WorkflowEngine(WorkflowServiceContract):
    def __init__(self, config: WorkflowsConfig, *, logger: Logger) -> None:
        self.config = config
        self.logger = logger.bind(component='workflows')

    @override
    async def run(
        self,
        workflow: WorkflowStart,
        context: ExecutionContext,
        steps: WorkflowSteps,
    ) -> TurnOutput:
        definitions = await steps.definitions(
            tuple(dict.fromkeys(step.agent for step in workflow.steps)),
        )
        problems = tuple(self._problems(workflow, context, steps.tools, definitions))
        if problems:
            await steps.notify(
                Notice(
                    code='command.workflow_refused',
                    params={
                        'name': workflow.name,
                        'reason': str(WorkflowError(*problems)),
                    },
                ),
            )
            return TurnOutput(text='')
        self.logger.info(
            'Workflow started name=%s digest=%s steps=%d',
            workflow.name,
            workflow.digest,
            len(workflow.steps),
        )
        execution = _Execution(
            self.config,
            workflow,
            context,
            steps,
            logger=self.logger,
        )
        output = await execution.run()
        self.logger.info(
            'Workflow finished name=%s ending=%s completed=%d/%d',
            workflow.name,
            output.ending,
            len(execution.outputs),
            len(workflow.steps),
        )
        return output

    def _problems(
        self,
        workflow: WorkflowStart,
        context: ExecutionContext,
        tools: frozenset[str],
        definitions: Mapping[str, SubagentDefinition],
    ) -> Iterator[str]:
        models = {
            f'{context.model.provider}/{context.model.model}',
            *self.config.models,
        }
        for index, step in enumerate(workflow.steps):
            base = f'steps[{index}]'
            definition = definitions.get(step.agent)
            if definition is None:
                yield f'{base}.agent: subagent {step.agent!r} is not available here'
                continue
            if (
                definition.model is not None
                and not definition.configured
                and definition.model not in models
            ):
                yield (
                    f'{base}.agent: model {definition.model!r} of subagent '
                    f'{step.agent!r} is not in workflows.models'
                )
            for position, name in enumerate(step.tools):
                if name not in tools:
                    yield f'{base}.tools[{position}]: tool {name!r} is not available to steps here'
                elif definition.tools is not None and name not in definition.tools:
                    yield f'{base}.tools[{position}]: subagent {step.agent!r} does not have tool {name!r}'


class _Execution:
    """One run of a workflow; it lives and ends with the turn that started it."""

    def __init__(
        self,
        config: WorkflowsConfig,
        workflow: WorkflowStart,
        context: ExecutionContext,
        steps: WorkflowSteps,
        *,
        logger: Logger,
    ) -> None:
        self.limit = config.max_output_chars
        self.workflow = workflow
        self.steps = steps
        self.logger = logger
        self.loop = asyncio.get_running_loop()
        self.slots = asyncio.Semaphore(config.max_concurrency)
        self.telling = asyncio.Lock()
        self.settled = {step.id: asyncio.Event() for step in workflow.steps}
        self.outputs = dict[str, str]()
        self.late = False
        self.budget = SharedBudget(workflow.budget)
        context.shared_budget = self.budget
        context.deadline = min(context.deadline, self.loop.time() + config.timeout)
        # NOTE: subagents stop this long before the deadline and need as long to start
        self.margin = context.budget.min_iteration_budget
        self.cutoff = context.deadline - self.margin

    async def run(self) -> TurnOutput:
        workflow = self.workflow
        await self._tell('started', name=workflow.name, total=len(workflow.steps))
        try:
            async with asyncio.timeout_at(self.cutoff), asyncio.TaskGroup() as group:
                for step in workflow.steps:
                    group.create_task(self._step(step))
        except TimeoutError:
            self.late = True
        if missing := [
            step.id for step in workflow.steps if step.id not in self.outputs
        ]:
            await self._tell('incomplete', steps=', '.join(missing))
        return TurnOutput(
            text=self._answer(),
            ending='timeout'
            if self.late
            else 'exhausted'
            if self.budget.exhausted
            else 'complete',
        )

    async def _step(self, step: WorkflowStep) -> None:
        try:
            for name in step.needs:
                await self.settled[name].wait()
            if any(name not in self.outputs for name in step.needs):
                return
            async with self.slots:
                if self.loop.time() > self.cutoff - self.margin:
                    self.late = True
                    return
                if self.budget.exhausted:
                    return
                succeeded = await self._run(step)
        finally:
            self.settled[step.id].set()
        done, total = len(self.outputs), len(self.workflow.steps)
        if not succeeded:
            await self._tell('step_failed', step=step.id)
        elif done < total:
            await self._tell('step_done', step=step.id, done=done, total=total)

    async def _run(self, step: WorkflowStep) -> bool:
        try:
            task = render_task(
                step,
                {
                    **self.workflow.inputs,
                    **{
                        name: external_content('step', self.outputs[name])
                        for name in step.needs
                    },
                },
            )
        except WorkflowError as error:
            self.logger.warning(
                'Workflow step failed name=%s step=%s: %s',
                self.workflow.name,
                step.id,
                error,
            )
            return False
        guidance = self.workflow.guidance
        result = await self.steps.step(
            step.agent,
            f'{guidance}\n\n{task}' if guidance else task,
            step.tools,
        )
        if result.error:
            self.late = self.late or self.loop.time() >= self.cutoff
            self.logger.warning(
                'Workflow step failed name=%s step=%s',
                self.workflow.name,
                step.id,
            )
            return False
        self.outputs[step.id] = _clip(result.content, self.limit)
        return True

    def _answer(self) -> str:
        """The finished outputs that no finished step has used."""
        steps = [step for step in self.workflow.steps if step.id in self.outputs]
        used = {name for step in steps for name in step.needs}
        last = [step.id for step in steps if step.id not in used]
        if len(last) == 1:
            return self.outputs[last[0]]
        return _clip(
            '\n\n'.join(f'**{name}**\n\n{self.outputs[name]}' for name in last),
            self.limit,
        )

    async def _tell(self, event: str, **params: str | int) -> None:
        async with self.telling:
            try:
                await self.steps.notify(
                    Notice(code=f'command.workflow_{event}', params={**params}),
                )
            except Exception:
                self.logger.exception('Could not report workflow progress')
