"""What an approval card may still do once the run that opened it has ended."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import select

from app.contracts.runs import LocalOutcome, RunClaim, RunOrigin
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from app.features.interactions.entities import Interaction, ResponseInput
from app.features.interactions.exceptions import RUN_ENDED, InteractionRefusedError
from app.features.runs.entities import ADMIN
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from lib.temporal import ClockManager
from tests.helpers.conversation_events import start_card

from .test_approvals_pg import _Ask, ask

__all__ = ['ask']
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_NEW_CARD = 'it waits for the person'


def _runs(ask: _Ask) -> LocalRuns:
    return LocalRuns(
        ask.database,
        GUIDManager(),
        ClockManager(),
        lambda: ask.interactions,
    )


async def _end(ask: _Ask, run: RunClaim, outcome: LocalOutcome) -> None:
    await _runs(ask).finish(run, outcome)


async def _press(ask: _Ask, card: UUID, index: int = 0) -> Interaction:
    return await ask.interactions.resolve(
        card,
        ask.account,
        ResponseInput(index=index),
        channel='assistant',
        chat=str(ask.account),
        via='button',
    )


async def _status(ask: _Ask, card: UUID) -> str:
    return (await ask.interactions.get(card)).status


async def _continued(ask: _Ask, minutes: int = 6) -> int:
    ask.clock.advance(timedelta(minutes=minutes))
    await ask.interactions.sweep()
    async with ask.database.transaction() as session:
        turn = await TurnRepository(session, GUIDManager(), ask.interactions).claim(
            ask.clock.now(),
            sources=('continuation:assistant',),
        )
        return int(turn is not None and turn.saved is None and not turn.blocked)


async def _opened(ask: _Ask) -> tuple[RunClaim, UUID]:
    run = await ask.run()
    assert _NEW_CARD in await ask.call(run=run)
    [card] = await ask.cards()
    return run, card.id


async def test_a_card_outlives_a_turn_that_ended_well(ask: _Ask) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    assert await _continued(ask) == 1
    assert await ask.call(run=await ask.run()) == 'ran'


@pytest.mark.parametrize('outcome', ['failed', 'cancelled'])
async def test_an_open_card_closes_with_its_turn(
    ask: _Ask,
    outcome: LocalOutcome,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, outcome)
    assert await _status(ask, card) == 'cancelled'
    with pytest.raises(InteractionRefusedError) as refused:
        await _press(ask, card)
    assert refused.value.reason == RUN_ENDED
    assert await _continued(ask) == 0
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == 0


async def test_an_approval_nothing_started_dies_with_the_turn(ask: _Ask) -> None:
    run, card = await _opened(ask)
    await _press(ask, card)
    await _end(ask, run, 'failed')
    assert await _status(ask, card) == 'cancelled'
    assert await _continued(ask) == 0
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == 0


async def test_an_approval_being_carried_out_survives_the_turn(ask: _Ask) -> None:
    run, card = await _opened(ask)
    await start_card(ask.database, await _press(ask, card), ask.account)
    await _end(ask, run, 'failed')
    assert await _status(ask, card) == 'consumed'
    assert await ask.call() == 'ran'


async def test_a_spent_approval_is_never_cancelled(ask: _Ask) -> None:
    run, card = await _opened(ask)
    await _press(ask, card)
    assert await ask.call(run=run) == 'ran'
    await _end(ask, run, 'failed')
    assert await _status(ask, card) == 'resolved'
    assert await _continued(ask) == 0


async def test_the_cards_of_helpers_close_with_the_turn_around_them(
    ask: _Ask,
) -> None:
    outer = await ask.run()
    origin = RunOrigin(
        agent='scout',
        actor='person',
        channel='assistant',
        chat=str(ask.account),
        account=str(ask.account),
    )
    inner = outer
    for _ in range(2):
        nested = origin.model_copy(update={'run_id': inner.run})
        inner = await _runs(ask).start(nested, 'x', source='chat', timeout_s=60)
    await ask.call(run=inner)
    [card] = await ask.cards()
    await _end(ask, inner, 'succeeded')
    assert await _status(ask, card.id) == 'pending'
    await _end(ask, outer, 'failed')
    assert await _status(ask, card.id) == 'cancelled'


@pytest.mark.parametrize('delay', [0.0, 0.005, 0.02])
@pytest.mark.parametrize('end_first', [False, True])
async def test_the_end_of_a_turn_and_the_start_of_the_next_agree(
    ask: _Ask,
    end_first: bool,
    delay: float,
) -> None:
    run, card = await _opened(ask)
    pressed = await _press(ask, card)

    async def end() -> None:
        await asyncio.sleep(0 if end_first else delay)
        await _end(ask, run, 'failed')

    async def start() -> None:
        await asyncio.sleep(delay if end_first else 0)
        await start_card(ask.database, pressed, ask.account)

    async with asyncio.timeout(5):
        ended, started = await asyncio.gather(end(), start(), return_exceptions=True)
    assert ended is None
    assert started is None or isinstance(started, ValueError)
    carried = started is None
    assert await _status(ask, card) == ('consumed' if carried else 'cancelled')
    assert (await ask.call() == 'ran') is carried


@pytest.mark.parametrize('end_first', [False, True])
async def test_the_end_of_a_turn_and_a_press_do_not_deadlock(
    ask: _Ask,
    end_first: bool,
) -> None:
    run, card = await _opened(ask)
    pair = [_end(ask, run, 'failed'), _press(ask, card)]
    async with asyncio.timeout(5):
        results = await asyncio.gather(
            *(pair if end_first else reversed(pair)),
            return_exceptions=True,
        )
    errors = [error for error in results if isinstance(error, BaseException)]
    assert all(isinstance(error, InteractionRefusedError) for error in errors)
    assert await _status(ask, card) == 'cancelled'


async def test_a_question_nobody_answered_is_not_retried(ask: _Ask) -> None:
    _, card = await _opened(ask)
    assert not await ask.interactions.retries(card)
    assert await _status(ask, card) == 'pending'
    assert not await ask.interactions.retries(uuid4())


async def _notices(ask: _Ask) -> list[JsonValue]:
    async with ask.database.session() as session:
        found = await session.scalars(
            select(EventRecord.body)
            .join(
                EventConversationRecord,
                EventConversationRecord.id == EventRecord.conversation_id,
            )
            .join(
                ConversationRecord,
                ConversationRecord.id == EventConversationRecord.chat_id,
            )
            .where(
                ConversationRecord.chat_id == str(ask.account),
                EventRecord.kind == 'notice',
            ),
        )
        return [body['code'] for body in found if isinstance(body, dict)]


async def _latest(ask: _Ask, card: UUID) -> UUID:
    async with ask.database.session() as session:
        found = await session.scalar(
            select(AgentRunRecord.id).where(AgentRunRecord.interaction_id == card),
        )
        assert found is not None
        return found


@pytest.mark.parametrize('minutes', [0, 6, 16, 90])
@pytest.mark.parametrize('index', [0, 1])
async def test_sweeps_leave_a_waiting_answer_in_its_original_turn(
    ask: _Ask,
    minutes: int,
    index: int,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card, index)
    queued = await _latest(ask, card)
    ask.clock.advance(timedelta(minutes=minutes))
    await asyncio.gather(ask.interactions.sweep(), ask.interactions.sweep())
    assert await ask.interactions.retries(card)
    assert await _status(ask, card) == 'resolved'
    assert await _notices(ask) == []
    async with ask.database.session() as session:
        rows = await session.scalars(
            select(AgentRunRecord.id).where(
                AgentRunRecord.interaction_id == card,
                AgentRunRecord.status == 'queued',
            ),
        )
        assert rows.one() == queued


@pytest.mark.parametrize('started', [False, True])
async def test_stopping_the_answer_closes_its_unspent_approval(
    ask: _Ask,
    started: bool,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    queued = await _latest(ask, card)
    if started:
        assert await _continued(ask) == 1
    async with ask.database.transaction() as session:
        await RunRepository(session, GUIDManager(), ask.interactions).cancel(
            ADMIN,
            queued,
            ask.clock.now(),
        )
    assert await _status(ask, card) == 'expired'
    assert await _continued(ask, 16) == 0
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == 0


@pytest.mark.parametrize('spent', [False, True])
async def test_worker_failure_never_repeats_an_approval(ask: _Ask, spent: bool) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    async with ask.database.transaction() as session:
        turn = await TurnRepository(session, GUIDManager()).claim(
            ask.clock.now(),
            sources=('continuation:assistant',),
        )
    assert turn is not None
    if spent:
        assert await ask.call(run=turn.claim) == 'ran'
    async with ask.database.transaction() as session:
        await TurnRepository(session, GUIDManager(), ask.interactions).end(
            turn,
            'failed',
            ask.clock.now(),
        )
    assert await _continued(ask, 16) == 0
    assert await _status(ask, card) == ('resolved' if spent else 'expired')
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == int(spent)
    assert len(await _notices(ask)) == 1
