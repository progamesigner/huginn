from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.runs import LocalRunsContract, RunClaim, RunOrigin
from app.features.agents.contracts import (
    RunGuidance,
    TurnServiceContract,
    current_guidance,
)
from app.features.agents.entities import TurnRequest
from app.features.agents.services import _turn_scope
from app.features.tools.schedules.runner import ScheduledTurnRunner


def _runner(turns: TurnServiceContract) -> ScheduledTurnRunner:
    return ScheduledTurnRunner(
        MagicMock(),
        lambda: turns,
        runs=lambda: MagicMock(spec=LocalRunsContract),
    )


async def test_claim_is_active_only_while_answering() -> None:
    claim = RunClaim(run=uuid4(), number=2)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        run_id=uuid4(),
    )
    turns = AsyncMock(spec=TurnServiceContract)

    async def handle(request: TurnRequest, reply: object) -> None:
        guidance = current_guidance()
        assert isinstance(guidance, RunGuidance)
        assert guidance.claim == request.claim == claim
        assert request.agent_run_id == origin.run_id
        assert not request.background
        raise RuntimeError('worker must settle the failure')

    turns.handle.side_effect = handle
    with pytest.raises(RuntimeError, match='worker must settle'):
        await _runner(turns).answer(claim, 'result', origin)
    assert current_guidance() is None


async def test_unavailable_service_leaves_failure_to_worker() -> None:
    runner = ScheduledTurnRunner(MagicMock(), lambda: None)
    origin = RunOrigin(agent='scout', actor='u', channel='tg', chat='42')
    with pytest.raises(RuntimeError, match='No turn service'):
        await runner.answer(RunClaim(run=uuid4(), number=1), 'digest', origin)


async def test_background_depth_reaches_the_tools_of_the_woken_turn() -> None:

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = _runner(turns)
    origin = RunOrigin(agent='scout', actor='u', channel='tg', chat='42', depth=4)
    await runner.answer(RunClaim(run=uuid4(), number=1), 'background result', origin)
    request = turns.handle.call_args.args[0]
    scope = _turn_scope(request, 'scout', logger=MagicMock())
    assert scope.run_origin().depth == 4


async def test_a_scheduled_turn_keeps_the_denials_it_was_created_under() -> None:

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = _runner(turns)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        denied_tools=('mcp__mail__send',),
    )

    await runner.answer(RunClaim(run=uuid4(), number=1), 'digest', origin)

    request = turns.handle.call_args.args[0]
    assert request.denied_tools == {'mcp__mail__send'}
    scope = _turn_scope(request, 'scout', logger=MagicMock())
    assert scope.run_origin().denied_tools == ('mcp__mail__send',)


async def test_a_continued_answer_is_not_typed_by_the_person() -> None:

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = _runner(turns)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        interaction_id=uuid4(),
    )

    await runner.answer(RunClaim(run=uuid4(), number=1), '[Answer to "Q": OK]', origin)

    assert turns.handle.call_args.args[0].prompts[0].origin == 'interaction'


@pytest.mark.parametrize('interaction', [False, True])
async def test_a_later_turn_keeps_everyone_who_took_part(interaction: bool) -> None:

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = _runner(turns)
    first, second = str(uuid4()), str(uuid4())
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        participants=(first, second),
        interaction_id=uuid4() if interaction else None,
    )

    await runner.answer(RunClaim(run=uuid4(), number=1), 'digest', origin)

    scope = _turn_scope(turns.handle.call_args.args[0], 'scout', logger=MagicMock())
    assert set(scope.participants) == {first, second}
