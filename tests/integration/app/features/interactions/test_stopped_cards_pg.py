"""What an approval card may still do once the run that opened it has ended."""

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import select, update

from app.contracts.runs import LocalOutcome, RunClaim, RunOrigin
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from app.features.interactions.entities import Interaction, ResponseInput
from app.features.interactions.exceptions import RUN_ENDED, InteractionRefusedError
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.sources.sqlalchemy import (
    InteractionApprovalRecord,
    InteractionRecord,
)
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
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
    await asyncio.gather(*ask.interactions._tasks)
    return len(ask.turns.run.await_args_list)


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


@pytest.mark.parametrize('spent', [False, True])
async def test_the_sweep_retries_a_failed_turn_only_while_its_approval_is_unspent(
    ask: _Ask,
    spent: bool,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    execution = await start_card(
        ask.database,
        await _press(ask, card),
        ask.account,
    )
    assert execution.claim is not None
    if spent:
        assert await ask.call(run=execution.claim) == 'ran'
    await _end(ask, execution.claim, 'failed')
    assert await ask.interactions.retries(card) is not spent
    assert await _continued(ask) == (0 if spent else 1)


@pytest.mark.parametrize(
    ('minutes', 'swept', 'expected'),
    [(0, 6, True), (13, 1, True), (14, 0, False)],
)
async def test_an_approval_is_retried_only_while_a_sweep_still_comes(
    ask: _Ask,
    minutes: int,
    swept: int,
    expected: bool,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    ask.clock.advance(timedelta(minutes=minutes))
    assert await ask.interactions.retries(card) is expected
    # NOTE: a person who was asked to send it again must not get it done twice
    assert await _continued(ask, swept) == (1 if expected else 0)


async def test_an_approval_that_expires_before_the_sweep_is_given_up(
    ask: _Ask,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    async with ask.database.transaction() as session:
        await session.execute(
            update(InteractionRecord)
            .where(InteractionRecord.id == card)
            .values(expires_at=ask.clock.now() + timedelta(minutes=3)),
        )
    assert not await ask.interactions.retries(card)
    assert await _status(ask, card) == 'expired'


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


async def test_an_approval_no_turn_could_carry_out_asks_once_to_resend(
    ask: _Ask,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    ask.turns.run.side_effect = ConnectionError('the model is down')
    await _press(ask, card)
    assert await _continued(ask) == 1
    assert (await _status(ask, card), await _notices(ask)) == ('resolved', [])
    await _continued(ask, minutes=10)
    assert await _status(ask, card) == 'cancelled'
    await _continued(ask, minutes=1)
    # NOTE: so that a recovery of the same press stays silent
    assert await ask.interactions.retries(card)
    assert await _notices(ask) == ['callback.run_ended']
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == 0


async def test_a_rejected_card_no_turn_could_answer_closes_silently(
    ask: _Ask,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    ask.turns.run.side_effect = ConnectionError('the model is down')
    await _press(ask, card, index=1)
    await _continued(ask, minutes=16)
    assert (await _status(ask, card), await _notices(ask)) == ('cancelled', [])
    assert _NEW_CARD in await ask.call(run=await ask.run())
    assert ask.calls == 0


async def test_only_a_dead_turn_loses_its_approval_when_the_window_closes(
    ask: _Ask,
) -> None:
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await start_card(ask.database, await _press(ask, card), ask.account)
    assert await _continued(ask, minutes=16) == 0
    assert (await _status(ask, card), await _notices(ask)) == ('consumed', [])
    # NOTE: past the turn's timeout, which is how the run of a killed process ends
    async with ask.database.transaction() as session:
        await RunRepository(session, GUIDManager()).sweep(
            datetime.now(UTC) + timedelta(minutes=5),
        )
    await _continued(ask, minutes=1)
    assert await _status(ask, card) == 'cancelled'
    assert await _notices(ask) == ['callback.run_ended']


async def test_an_approval_waits_while_the_chat_still_answers(ask: _Ask) -> None:
    run, card = await _opened(ask)
    ask.turns.run.side_effect = ConnectionError('the model is down')
    await _press(ask, card)
    await _continued(ask, minutes=16)
    assert (await _status(ask, card), await _notices(ask)) == ('resolved', [])
    await _end(ask, run, 'succeeded')
    await _continued(ask, minutes=1)
    assert await _status(ask, card) == 'cancelled'


async def test_the_window_leaves_answered_and_spent_approvals_alone(
    ask: _Ask,
) -> None:
    run, card = await _opened(ask)
    await _press(ask, card)
    assert await ask.call(run=run) == 'ran'
    await _end(ask, run, 'failed')
    again = await ask.run()
    await ask.call(run=again)
    [other] = await ask.cards()
    await _end(ask, again, 'succeeded')
    pressed = await _press(ask, other.id)
    execution = await start_card(ask.database, pressed, ask.account)
    assert execution.claim is not None
    await _end(ask, execution.claim, 'succeeded')
    await _continued(ask, minutes=16)
    assert await _status(ask, card) == 'resolved'
    assert await _status(ask, other.id) == 'consumed'
    assert await _notices(ask) == []


async def _lost(ask: _Ask) -> UUID:
    """An approval that no turn has carried out when the window closes."""
    run, card = await _opened(ask)
    await _end(ask, run, 'succeeded')
    await _press(ask, card)
    ask.clock.advance(timedelta(minutes=16))
    return card


async def test_an_ended_conversation_still_asks_once_to_resend(ask: _Ask) -> None:
    card = await _lost(ask)
    async with ask.database.transaction() as session:
        await session.execute(
            update(EventConversationRecord)
            .where(
                EventConversationRecord.id
                == select(InteractionRecord.conversation_id)
                .where(InteractionRecord.id == card)
                .scalar_subquery(),
            )
            .values(ended_at=ask.clock.now()),
        )
    await ask.interactions.sweep()
    await ask.interactions.sweep()
    assert await _status(ask, card) == 'cancelled'
    assert await _notices(ask) == ['callback.run_ended']


async def test_a_card_that_cannot_be_closed_holds_up_nothing_else(ask: _Ask) -> None:
    lost = await _lost(ask)
    run = await ask.run()
    await ask.call('b@c', run=run)
    [other] = await ask.cards()
    await _end(ask, run, 'succeeded')
    await _press(ask, other.id)
    ask.clock.advance(timedelta(minutes=6))
    with patch.object(InteractionRepository, 'lapse', side_effect=ValueError('no')):
        assert await _continued(ask, minutes=0) == 1
    assert await _status(ask, lost) == 'resolved'


async def test_an_approval_spent_while_the_window_closes_is_left_alone(
    ask: _Ask,
) -> None:
    card = await _lost(ask)
    async with ask.database.transaction() as session:
        await session.execute(
            select(InteractionRecord.id)
            .where(InteractionRecord.id == card)
            .with_for_update(key_share=True),
        )
        sweeping = asyncio.create_task(ask.interactions.sweep())
        await asyncio.sleep(0.5)
        assert not sweeping.done()
        now = ask.clock.now()
        session.add(
            InteractionApprovalRecord(
                id=uuid4(),
                interaction_id=card,
                approver_account_id=ask.account,
                payload_digest=b'x' * 32,
                token_hash=uuid4().bytes * 2,
                expires_at=now + timedelta(minutes=1),
                consumed_at=now,
                created_at=now,
            ),
        )
    await sweeping
    assert (await _status(ask, card), await _notices(ask)) == ('resolved', [])


async def _race(delay: float, *works: Awaitable[object]) -> list[object]:
    async def late(position: int, work: Awaitable[object]) -> object:
        await asyncio.sleep(position * delay)
        return await work

    async with asyncio.timeout(20):
        return await asyncio.gather(
            *(late(position, work) for position, work in enumerate(works)),
            return_exceptions=True,
        )


@pytest.mark.parametrize('delay', [0, 0.005, 0.02])
async def test_sweeps_that_race_the_recovery_ask_once(ask: _Ask, delay: float) -> None:
    card = await _lost(ask)
    sweep, retries = ask.interactions.sweep, ask.interactions.retries
    first, silent, second = await _race(delay, sweep(), retries(card), sweep())
    assert (first, second) == (None, None)
    assert isinstance(silent, bool)
    # NOTE: the recovery asks by itself when it may not stay silent
    assert (not silent) + len(await _notices(ask)) == 1


@pytest.mark.parametrize('delay', [0, 0.005, 0.02])
async def test_a_turn_that_starts_as_the_window_closes_carries_out_or_asks(
    ask: _Ask,
    delay: float,
) -> None:
    card = await _lost(ask)
    pressed, sweep = await ask.interactions.get(card), ask.interactions.sweep
    turn = start_card(ask.database, pressed, ask.account)
    first, execution, second = await _race(delay, sweep(), turn, sweep())
    assert (first, second) == (None, None)
    if isinstance(execution, ValueError):
        assert await _status(ask, card) == 'cancelled'
        assert await _notices(ask) == ['callback.run_ended']
    else:
        assert not isinstance(execution, BaseException)
        assert (await _status(ask, card), await _notices(ask)) == ('consumed', [])
