import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import override

import pytest

from app.contracts.notices import Notice
from app.contracts.workflows import WorkflowBudget, WorkflowStart, WorkflowStep
from app.core.history import external_content
from app.features.agents.contracts import (
    ExecutionContext,
    SubagentDefinition,
    WorkflowSteps,
)
from app.features.agents.entities import TurnOutput
from app.features.workflows.config import WorkflowsConfig
from app.features.workflows.services import WorkflowEngine
from lib.llm import ToolResultSegment
from tests.helpers.logging import make_logger
from tests.unit.app.features.subagents.test_subagents import context


def ext(text: str) -> str:
    return external_content('step', text)


def start(*steps: tuple[str, tuple[str, ...]], task: str = '') -> WorkflowStart:
    return WorkflowStart(
        name='flow',
        guidance='be brief',
        budget=WorkflowBudget(
            llm_calls=1,
            tool_calls=1,
            tokens=1,
            completion_tokens=1,
        ),
        inputs={'input': 'cats'},
        steps=tuple(
            WorkflowStep(
                id=name,
                agent='worker',
                needs=needs,
                task=task or f'{name}:' + ''.join(f'{{{{{need}}}}}' for need in needs),
            )
            for name, needs in steps
        ),
    )


class Calls(WorkflowSteps):
    """Stands in for the turn and its shared tool-call point."""

    def __init__(
        self,
        work: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self.tools = frozenset({'mail', 'search'})
        self.definition = SubagentDefinition('worker', 'default', 'work')
        self.granted = list[tuple[str, ...]]()
        self.work = work
        self.tasks = list[str]()
        self.notices = list[Notice]()
        self.active = 0
        self.peak = 0
        self.cancelled = 0

    @override
    async def definitions(
        self,
        names: Sequence[str],
    ) -> Mapping[str, SubagentDefinition]:
        return {'worker': self.definition}

    @override
    async def step(
        self,
        agent: str,
        task: str,
        tools: tuple[str, ...],
    ) -> ToolResultSegment:
        self.granted.append(tools)
        step = task.removeprefix('be brief\n\n')
        self.tasks.append(step)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            text = f'<{step}>' if self.work is None else await self.work(step)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1
        return ToolResultSegment(
            tool_call_id='id',
            content=text or 'broken',
            error=text is None,
        )

    @override
    async def notify(self, notice: Notice) -> None:
        self.notices.append(notice)

    def told(self) -> list[str]:
        return [
            notice.code.removeprefix('command.workflow_') for notice in self.notices
        ]


async def run(
    calls: Calls,
    workflow: WorkflowStart,
    parent: ExecutionContext | None = None,
    **limits: object,
) -> TurnOutput:
    config = WorkflowsConfig.model_validate({'agents': ('parent',), **limits})
    budget = WorkflowBudget(
        llm_calls=config.max_llm_calls,
        tool_calls=config.max_tool_calls,
        tokens=config.max_tokens,
        completion_tokens=config.max_completion_tokens,
    )
    return await WorkflowEngine(config, logger=make_logger()).run(
        workflow.model_copy(update={'budget': budget}),
        parent or context(),
        calls,
    )


async def test_outputs_flow_to_dependents_and_only_the_last_is_answered() -> None:
    calls = Calls()
    output = await run(calls, start(('a', ()), ('b', ('a',)), ('c', ('a', 'b'))))
    b = f'b:{ext("<a:>")}'
    c = f'c:{ext("<a:>")}{ext(f"<{b}>")}'
    assert calls.tasks == ['a:', b, c]
    assert output == TurnOutput(text=f'<{c}>')
    assert calls.told() == ['started', 'step_done', 'step_done']
    assert calls.notices[0].params == {'name': 'flow', 'total': 3}
    assert calls.notices[2].params == {'step': 'b', 'done': 2, 'total': 3}


async def test_a_step_may_come_before_the_step_it_needs() -> None:
    calls = Calls()
    await run(calls, start(('b', ('a',)), ('a', ())))
    assert calls.tasks == ['a:', f'b:{ext("<a:>")}']


async def test_guidance_reaches_every_step_verbatim() -> None:
    calls = Calls()
    workflow = start(('a', ()), ('b', ())).model_copy(
        update={'guidance': 'keep {{input}}'},
    )
    await run(calls, workflow)
    assert calls.tasks == ['keep {{input}}\n\na:', 'keep {{input}}\n\nb:']


async def test_output_with_placeholders_is_never_expanded_again() -> None:
    async def work(step: str) -> str:
        return '{{input}} {{b}}' if step == 'a:' else step

    calls = Calls(work)
    output = await run(calls, start(('a', ()), ('b', ('a',))))
    assert output.text == f'b:{ext("{{input}} {{b}}")}'


@pytest.mark.parametrize('limit', [1, 2, 3])
async def test_independent_steps_run_together_up_to_the_ceiling(limit: int) -> None:
    gate = asyncio.Event()

    async def work(step: str) -> str:
        await gate.wait()
        return step

    calls = Calls(work)
    task = asyncio.create_task(
        run(
            calls,
            start(*((name, ()) for name in 'abcd')),
            max_concurrency=limit,
        ),
    )
    await asyncio.sleep(0.01)
    assert calls.active == limit
    gate.set()
    output = await task
    assert calls.peak == limit
    assert output.text == '**a**\n\na:\n\n**b**\n\nb:\n\n**c**\n\nc:\n\n**d**\n\nd:'


async def test_a_ready_step_does_not_wait_for_an_unrelated_one() -> None:
    slow = asyncio.Event()

    async def work(step: str) -> str:
        if step == 'slow:':
            await slow.wait()
        elif step.startswith('next'):
            slow.set()
        return step

    calls = Calls(work)
    await asyncio.wait_for(
        run(calls, start(('slow', ()), ('a', ()), ('next', ('a',)))),
        1,
    )
    assert calls.tasks[-1] == f'next:{ext("a:")}'


async def test_a_failure_stops_its_dependents_but_not_independent_steps() -> None:
    async def work(step: str) -> str | None:
        return None if step == 'bad:' else step

    calls = Calls(work)
    output = await run(
        calls,
        start(('ok', ()), ('bad', ()), ('child', ('bad', 'ok')), ('leaf', ('child',))),
        max_concurrency=1,
    )
    assert calls.tasks == ['ok:', 'bad:']
    # The finished work nobody used is still handed over.
    assert output == TurnOutput(text='ok:')
    assert calls.told() == ['started', 'step_done', 'step_failed', 'incomplete']
    assert calls.notices[2].params == {'step': 'bad'}
    assert calls.notices[3].params == {'steps': 'bad, child, leaf'}


async def test_the_total_time_stops_running_and_waiting_steps() -> None:
    async def work(step: str) -> str:
        if step != 'a:':
            await asyncio.sleep(30)
        return step

    calls = Calls(work)
    output = await run(
        calls,
        start(('a', ()), ('b', ('a',)), ('c', ('b',))),
        context(seconds=0.15),
    )
    assert calls.tasks == ['a:', f'b:{ext("a:")}']
    assert calls.cancelled == 1
    assert output == TurnOutput(text='a:', ending='timeout')
    assert calls.notices[-1].params == {'steps': 'b, c'}


async def test_the_configured_time_can_only_shorten_the_turn() -> None:
    now = asyncio.get_running_loop().time()
    long, short = context(seconds=5000), context(seconds=30)
    before = short.deadline
    await run(Calls(), start(('a', ())), long, timeout=60)
    await run(Calls(), start(('a', ())), short, timeout=60)
    assert long.deadline == pytest.approx(now + 60, abs=5)
    assert short.deadline == before


async def test_no_step_starts_without_time_for_an_answer() -> None:
    calls = Calls()
    output = await run(calls, start(('a', ())), context(seconds=0.03))
    assert not calls.tasks
    assert output == TurnOutput(text='', ending='timeout')


async def test_stopping_the_turn_cancels_every_running_step() -> None:
    async def work(step: str) -> str:
        await asyncio.sleep(30)
        return step

    calls = Calls(work)
    task = asyncio.create_task(run(calls, start(('a', ()), ('b', ()), ('c', ('a',)))))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls.cancelled == 2
    assert calls.tasks == ['a:', 'b:']


async def test_outputs_and_the_answer_are_cut_at_the_ceiling() -> None:
    async def work(step: str) -> str:
        return 'x' * 5000

    calls = Calls(work)
    output = await run(
        calls,
        start(('a', ()), ('b', ()), ('c', ('a',))),
        max_output_chars=1000,
    )
    used = next(task for task in calls.tasks if task.startswith('c:'))
    assert used == f'c:{ext("x" * 981 + chr(10) + "[output truncated]")}'
    assert len(output.text) == 1000


async def test_unavailable_agents_are_refused_before_anything_runs() -> None:
    calls = Calls()
    workflow = start(('a', ()), ('b', ()))
    unknown = workflow.steps[1].model_copy(update={'agent': 'ghost'})
    output = await run(
        calls,
        workflow.model_copy(update={'steps': (workflow.steps[0], unknown)}),
    )
    assert output == TurnOutput(text='')
    assert not calls.tasks
    assert calls.notices == [
        Notice(
            code='command.workflow_refused',
            params={
                'name': 'flow',
                'reason': "steps[1].agent: subagent 'ghost' is not available here",
            },
        ),
    ]


@pytest.mark.parametrize(
    ('step', 'definition', 'reason'),
    [
        ({'tools': ('shell',)}, {}, "steps[0].tools[0]: tool 'shell'"),
        (
            {'tools': ('mail',)},
            {'tools': ('search',)},
            "steps[0].tools[0]: subagent 'worker' does not have tool 'mail'",
        ),
        ({}, {'model': 'upstream/costly'}, "model 'upstream/costly'"),
    ],
)
async def test_a_step_cannot_ask_for_more_than_it_may_have(
    step: dict[str, object],
    definition: dict[str, object],
    reason: str,
) -> None:
    calls = Calls()
    calls.definition = replace(calls.definition, **definition)
    workflow = start(('a', ()))
    changed = workflow.steps[0].model_copy(update=step)
    await run(calls, workflow.model_copy(update={'steps': (changed,)}))
    assert not calls.tasks
    assert calls.told() == ['refused']
    assert reason in str(calls.notices[0].params['reason'])


async def test_vault_model_requires_yaml_allowlist() -> None:
    for configured, model, models, tasks in (
        (False, 'upstream/costly', (), 0),
        (False, 'upstream/costly', ('upstream/costly',), 1),
        (False, 'upstream/parent', (), 1),
        (True, 'upstream/costly', (), 1),
    ):
        calls = Calls()
        calls.definition = SubagentDefinition(
            'worker',
            'config',
            'work',
            model=model,
            configured=configured,
        )
        await run(calls, start(('a', ())), models=models)
        assert len(calls.tasks) == tasks, (configured, model, models)


async def test_a_task_that_grows_too_large_fails_its_step() -> None:
    calls = Calls()
    workflow = start(('a', ()), task='{{input}}' * 100).model_copy(
        update={'inputs': {'input': 'x' * 3000}},
    )
    await run(calls, workflow)
    assert not calls.tasks
    assert calls.told() == ['started', 'step_failed', 'incomplete']


async def test_a_spent_budget_starts_no_more_steps() -> None:
    parent = context()

    async def work(step: str) -> str | None:
        assert parent.shared_budget is not None
        for _ in range(2):
            held = await parent.shared_budget.reserve(1, 20)
            if held is None:
                return None
            parent.shared_budget.settle(1 + held, 1)
        return step

    calls = Calls(work)
    output = await run(
        calls,
        start(('a', ()), ('b', ()), ('c', ())),
        parent,
        max_concurrency=1,
        max_llm_calls=3,
    )
    assert calls.tasks == ['a:', 'b:']
    assert output == TurnOutput(text='a:', ending='exhausted')


async def test_a_progress_message_that_fails_does_not_stop_the_work() -> None:
    class Mute(Calls):
        @override
        async def notify(self, notice: Notice) -> None:
            raise RuntimeError('outbox down')

    output = await run(Mute(), start(('a', ()), ('b', ('a',))))
    assert output.text == f'<b:{ext("<a:>")}>'
