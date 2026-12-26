"""Every topic of a private chat is a conversation of its own."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import override
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.contracts.runs import RunOrigin
from app.features.runs.entities import RunScope, ScheduleSpec
from lib.llm import CompletionChunk, CompletionRequest, TextChunk, ToolCallChunk

from .test_crash_cards_pg import Mail, age, linked, mailed, sends
from .test_crash_recovery_pg import (
    _EXECUTOR,
    Bot,
    Model,
    Process,
    eventually,
    says,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_PLANTS, _TRIPS = 11, 22
_DUE = """
UPDATE trigger_schedule SET next_run_at = now() - interval '1 second'
WHERE chat_id = (SELECT id FROM chat WHERE channel = :channel)
"""


class Echo(Model):
    """Repeats the last message; one that says `slow` hangs until the test frees it."""

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        said = request.messages[-1].model_dump_json()
        if 'slow' in said:
            self.stuck.set()
            await self.free.wait()
        yield TextChunk(text='slowly' if 'slow' in said else 'at once')


@pytest.fixture
def soon() -> Iterator[None]:
    with patch('app.features.channels.telegram.recovery.SWEEP', 0.1):
        yield


@pytest.fixture
def bot(database_url: str, redis_url: str) -> Bot:
    return Bot(database_url, redis_url)


async def rows(process: Process, query: str) -> list[tuple[object, ...]]:
    async with process.database.session() as session:
        found = await session.execute(text(query), {'channel': process.bot.name})
        return [tuple(row) for row in found]


async def threads(process: Process) -> list[tuple[object, ...]]:
    return await rows(
        process,
        'SELECT c.thread_key, c.ended_at IS NULL FROM conversation c'
        ' JOIN chat ON chat.id = c.chat_id WHERE chat.channel = :channel'
        ' ORDER BY c.thread_key, c.started_at',
    )


def seen(model: Model) -> str:
    return model.requests[-1].model_dump_json()


async def test_topics_answer_at_the_same_time_and_share_no_history(bot: Bot) -> None:
    async with bot.running(model := Echo()) as process:
        await process.receive(1, 'slow question about ferns', topic=_PLANTS)
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.receive(2, 'a train to Tainan', topic=_TRIPS)
        await bot.heard(1)
        await process.receive(3, 'hello from outside')
        await bot.heard(2)
        assert bot.places == [_TRIPS, None]
        model.free.set()
        await bot.heard(3)
        assert (bot.sent[-1], bot.places[-1]) == (('slowly', None), _PLANTS)

        await process.receive(4, 'and back again', topic=_TRIPS)
        await bot.heard(4)
        assert 'Tainan' in seen(model)
        assert 'ferns' not in seen(model)
        assert 'outside' not in seen(model)
        assert await threads(process) == [
            ('', True),
            (str(_PLANTS), True),
            (str(_TRIPS), True),
        ]


async def test_new_starts_only_its_own_topic_over(bot: Bot) -> None:
    async with bot.running(model := Echo()) as process:
        await process.receive(1, 'I grow ferns', topic=_PLANTS)
        await process.receive(2, 'I go to Tainan', topic=_TRIPS)
        await process.receive(3, 'I am outside')
        await bot.heard(3)
        await eventually(process.settled)
        await process.command(4, '/new', topic=_PLANTS)
        await bot.heard(4)
        assert bot.places[-1] == _PLANTS

        for number, topic, kept in (
            (5, _PLANTS, None),
            (6, _TRIPS, 'Tainan'),
            (7, None, 'outside'),
        ):
            await process.receive(number, 'what did I say', topic=topic)
            await bot.heard(number)
            assert [
                word for word in ('ferns', 'Tainan', 'outside') if word in seen(model)
            ] == ([kept] if kept else [])
        assert await threads(process) == [
            ('', True),
            (str(_PLANTS), False),
            (str(_PLANTS), True),
            (str(_TRIPS), True),
        ]


async def test_cancel_stops_only_the_work_of_its_own_topic(bot: Bot) -> None:
    async with bot.running(model := Echo()) as process:
        await process.receive(1, 'slow question', topic=_PLANTS)
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.command(2, '/cancel', topic=_TRIPS)
        await process.command(3, '/cancel')
        await bot.heard(2)
        assert await process.runs() == [('api', 'running', False)]
        assert sorted(bot.places, key=str) == [_TRIPS, None]

        await process.command(4, '/cancel', topic=_PLANTS)
        await bot.heard(3)
        assert bot.places[-1] == _PLANTS

        async def stopped() -> bool:
            return await process.runs() == [('api', 'cancelled', True)]

        await eventually(stopped)


async def test_a_card_is_answered_only_in_its_own_topic(bot: Bot) -> None:
    bot.agent = 'asks'
    await linked(bot)
    choices = [{'label': 'Taipei', 'value': 'tp'}, {'label': 'Tainan', 'value': 'tn'}]
    question = json.dumps({'question': 'Which city?', 'choices': choices})
    ask = ToolCallChunk(index=0, id='1', name='ask', arguments=question)
    said = [(TextChunk(text=word),) for word in ('Tell me.', 'Water them.', 'Booked.')]
    async with bot.running(model := Model((ask,), *said)) as process:
        await process.recovery.dispose()
        await process.receive(1, 'Book a table', topic=_TRIPS)
        await bot.heard(2)
        await eventually(process.settled)
        [card] = bot.buttons

        await process.receive(2, 'Tainan', topic=_PLANTS)
        await bot.heard(3)
        pending = 'SELECT i.status FROM interaction i JOIN chat ON chat.id = i.chat_id'
        pending += ' WHERE chat.channel = :channel'
        assert await rows(process, pending) == [('pending',)]
        assert 'Which city?' not in seen(model)

        # NOTE: as Telegram sends it once the card is too old to show: without its topic
        await process.press(3, card)
        await bot.heard(4)
        assert bot.places == [_TRIPS, _TRIPS, _PLANTS, _TRIPS]
        assert bot.sent[-1][0] == 'Booked.'
        assert await rows(process, pending) == [('consumed',)]
        assert 'Which city?' in seen(model)
        assert 'Water them.' not in seen(model)


@pytest.mark.usefixtures('soon')
async def test_a_restart_resumes_only_the_topic_it_interrupted(bot: Bot) -> None:
    async with bot.running(crashed := Echo()) as first:
        await first.receive(1, 'slow question', topic=_PLANTS)
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.receive(2, 'quick question', topic=_TRIPS)
        await bot.heard(1)
        await eventually(lambda: _left(first, 1))
        await first.die()
        async with bot.running(Model(says('resumed'))) as second:
            await bot.heard(2)
            await eventually(second.settled)
    assert bot.sent == [('at once', None), ('resumed', None)]
    assert bot.places == [_TRIPS, _PLANTS]


async def _left(process: Process, count: int) -> bool:
    return (
        sum(not ended for kind, _, ended in await process.runs() if kind == 'api')
        == count
    )


async def test_a_schedule_wakes_in_the_topic_it_was_made_in(bot: Bot) -> None:
    async with bot.running(model := Echo()) as process:
        await process.receive(1, 'I grow ferns', topic=_PLANTS)
        await process.receive(2, 'I go to Tainan', topic=_TRIPS)
        await bot.heard(2)
        await eventually(process.settled)
        chat = str(bot.chat)
        scope = RunScope(
            creator='agent:scout',
            executors=None,
            channel=bot.name,
            chat=chat,
        )
        made = RunOrigin(
            agent='scout',
            actor='u',
            channel=bot.name,
            chat=chat,
            thread_key=str(_PLANTS),
        )
        spec = ScheduleSpec(
            rrule='FREQ=DAILY',
            timezone='UTC',
            kind='turn',
            prompt='Remind me',
            origin_scope=made,
        )
        saved = await process.schedules.save(scope, spec)
        moved = made.model_copy(update={'thread_key': str(_TRIPS)})
        await process.schedules.save(
            scope,
            spec.model_copy(update={'origin_scope': moved, 'prompt': 'Water them'}),
            id=saved.id,
        )
        async with process.database.transaction() as session:
            await session.execute(text(_DUE), {'channel': bot.name})
        await process.schedules.dispatch()
        await bot.heard(3)
    assert bot.places[-1] == _PLANTS
    assert 'Water them' in seen(model)
    assert 'ferns' in seen(model)
    assert 'Tainan' not in seen(model)


async def test_runners_work_for_two_topics_at_once_in_their_own_workspaces(
    bot: Bot,
) -> None:
    bot.agent = 'hands'
    async with bot.running(Model()) as process:
        await process.receive(1, 'Tidy the ferns', topic=_PLANTS)
        await process.receive(2, 'Plan the trip', topic=_TRIPS)

        async def queued() -> bool:
            return len(await process.runs()) == 4

        await eventually(queued)
        claims = []
        for _ in range(2):
            taken = await process.client.post(
                '/v1/attempts',
                headers={'Authorization': 'Bearer runner-key'},
                json={'executors': [_EXECUTOR], 'wait': 1},
            )
            assert taken.status_code == 201
            claims.append(taken.json()['run'])
        kept = await rows(
            process,
            'SELECT c.id FROM conversation c JOIN chat ON chat.id = c.chat_id'
            ' WHERE chat.channel = :channel',
        )
        assert {claim['workspace_key'] for claim in claims} == {
            f'conv:{identifier}' for (identifier,) in kept
        }


async def test_a_deleted_topic_gets_one_try_and_nothing_reaches_the_main_chat(
    bot: Bot,
) -> None:
    bot.gone.add(_PLANTS)
    async with bot.running(Echo()) as process:
        await process.receive(1, 'Still there?', topic=_PLANTS)
        await bot.heard(1)

        async def failed() -> bool:
            return await rows(
                process,
                'SELECT d.status, d.last_error FROM conversation_event_message d'
                ' JOIN conversation_event e ON e.id = d.event_id'
                ' JOIN conversation c ON c.id = e.conversation_id'
                ' JOIN chat ON chat.id = c.chat_id WHERE chat.channel = :channel'
                " AND d.direction = 'out'",
            ) == [('failed', 'ThreadNotFound')]

        await eventually(failed)
        await process.receive(2, 'Anyone?')
        await bot.heard(2)
        await asyncio.sleep(1)
    assert bot.places == [_PLANTS, None]


@pytest.mark.parametrize('busy', [_TRIPS, _PLANTS])
async def test_an_approved_turn_waits_only_for_its_own_topic(
    bot: Bot,
    busy: int,
) -> None:
    bot.agent, bot.mcp = 'mails', Mail()
    await linked(bot)
    rounds = [sends(), says('Please approve.'), sends(), says('This one too.')]
    async with bot.running(model := Model(*rounds)) as process:
        await process.recovery.dispose()
        for number, topic in ((1, _PLANTS), (2, _TRIPS)):
            await process.receive(number, 'Mail Ann', topic=topic)
            await bot.heard(number * 2)
            await eventually(process.settled)
        assert bot.places == [_PLANTS, _PLANTS, _TRIPS, _TRIPS]
        await process.receive(3, 'Anything else?', topic=busy)
        await asyncio.wait_for(model.stuck.wait(), 8)
        model.rounds.extend((sends(), says('Sent.')))
        await process.press(4, 9001)
        await process.press(4, 9001)

        async def answers() -> list[tuple[object, ...]]:
            return await rows(
                process,
                'SELECT c.thread_key, i.status, r.status, r.conversation_id=i.conversation_id,'
                " (SELECT count(*) FROM conversation_event e WHERE e.kind='answer'"
                ' AND e.interaction_id=i.id) FROM interaction i'
                ' JOIN chat ON chat.id=i.chat_id LEFT JOIN agent_run r ON r.interaction_id=i.id'
                ' JOIN conversation c ON c.id=i.conversation_id'
                ' WHERE chat.channel=:channel ORDER BY c.thread_key',
            )

        for _ in range(3):
            await age(process)
        await process.interactions.sweep()
        untouched = (str(_TRIPS), 'pending', None, None, 0)
        finished = [(str(_PLANTS), 'consumed', 'succeeded', True, 1), untouched]
        if busy == _PLANTS:
            assert await answers() == [
                (str(_PLANTS), 'resolved', 'queued', True, 0),
                untouched,
            ]
            assert mailed(bot) == 0
            model.rounds.insert(0, says('Ready.'))
        else:
            await bot.heard(5)

            async def delivered() -> bool:
                return await answers() == finished

            await eventually(delivered)
            assert bot.places[-1] == _PLANTS
            assert mailed(bot) == 1
            model.rounds.append(says('Ready.'))
        model.free.set()
        await bot.heard(6)
        await eventually(process.settled)
        assert await answers() == finished
        assert mailed(bot) == 1
        replies = [
            (body, place)
            for (body, _), place in zip(bot.sent[4:], bot.places[4:], strict=True)
        ]
        assert sorted(replies) == [('Ready.', busy), ('Sent.', _PLANTS)]
