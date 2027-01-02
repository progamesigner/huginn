"""A scheduled turn works beside its chat and survives the process that started it."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import override
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.contracts.runs import RunOrigin
from app.features.runs.entities import RunScope, ScheduleSpec
from lib.llm import CompletionChunk, CompletionRequest, TextChunk

from .test_crash_recovery_pg import (
    _EXECUTOR,
    Bot,
    Model,
    Process,
    asks,
    eventually,
    says,
)
from .test_topics_pg import _DUE

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_LAPSE = """
UPDATE agent_run SET not_before_at = now() WHERE status = 'running'
AND chat_id = (SELECT id FROM chat WHERE channel = :channel)
"""
_REOPEN = """
UPDATE agent_run SET status = 'running', finished_at = NULL, not_before_at = now()
WHERE chat_id = (SELECT id FROM chat WHERE channel = :channel)
"""
_FAILED = '[System] I could not finish the scheduled job “Check the parcel”.'
_MIDWAY = f'{_FAILED} Some actions may already be done, so I did not try it again.'


class Watcher(Model):
    """Hangs on the scheduled check until the test frees it; answers people at once."""

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        if 'parcel' in request.messages[-1].model_dump_json():
            self.stuck.set()
            await self.free.wait()
            yield TextChunk(text='It arrived.')
        else:
            yield TextChunk(text='Hello.')


class Broken(Model):
    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        raise RuntimeError('the model is down')
        yield


@pytest.fixture(autouse=True)
def soon() -> Iterator[None]:
    with (
        patch('app.features.runs.background.POLL', 0.1),
        patch('app.features.runs.repositories.background.RETRY', timedelta()),
    ):
        yield


@pytest.fixture
def bot(database_url: str, redis_url: str) -> Bot:
    return Bot(database_url, redis_url)


async def save(process: Process) -> None:
    bot = process.bot
    await process.schedules.save(
        RunScope(
            creator=f'agent:{bot.agent}',
            executors=None,
            channel=bot.name,
            chat=str(bot.chat),
        ),
        ScheduleSpec(
            rrule='FREQ=DAILY',
            timezone='UTC',
            kind='turn',
            prompt='Check the parcel',
            origin_scope=RunOrigin(
                agent=bot.agent,
                actor='u',
                channel=bot.name,
                chat=str(bot.chat),
            ),
        ),
    )


async def execute(process: Process, statement: str) -> None:
    async with process.database.transaction() as session:
        await session.execute(text(statement), {'channel': process.bot.name})


async def come_due(process: Process) -> None:
    await execute(process, _DUE)
    await process.schedules.dispatch()


async def ended(process: Process, *statuses: str) -> None:
    async def check() -> bool:
        return await process.runs() == [('api', status, True) for status in statuses]

    await eventually(check)


async def test_a_chat_goes_on_while_a_check_runs(bot: Bot) -> None:
    async with bot.running(model := Watcher()) as process:
        await save(process)
        await come_due(process)
        await asyncio.wait_for(model.stuck.wait(), 8)

        await process.receive(1, 'How are you?')
        assert await bot.heard(1) == [('Hello.', None)]
        # The chat's own turn must not take the check for something to do.
        assert 'parcel' not in str(model.requests[-1])

        model.free.set()
        assert (await bot.heard(2))[1] == ('It arrived.', None)
        await ended(process, 'succeeded', 'succeeded')
        await process.receive(2, 'Thanks')
        await bot.heard(3)
        assert 'Check the parcel' in str(model.requests[-1])
        assert 'It arrived.' in str(model.requests[-1])


async def test_a_check_starts_while_the_chat_is_busy(bot: Bot) -> None:
    async with bot.running(model := Watcher()) as process:
        await process.receive(1, 'Where is my parcel?')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await save(process)
        await come_due(process)

        async def both() -> bool:
            return len(model.requests) == 2

        await eventually(both)
        model.free.set()
        await bot.heard(2)
        await ended(process, 'succeeded', 'succeeded')


async def test_a_check_cut_off_before_it_did_anything_runs_again(bot: Bot) -> None:
    async with bot.running(crashed := Model()) as first:
        await save(first)
        await come_due(first)
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.die()
        await execute(first, _LAPSE)
        async with bot.running(model := Model(says('It arrived.'))) as second:
            assert await bot.heard(1) == [('It arrived.', None)]
            await ended(second, 'succeeded')
            await asyncio.sleep(0.5)
    assert (len(bot.sent), len(model.requests)) == (1, 1)
    assert str(model.requests[0]).count('Check the parcel') == 1


async def test_a_check_cut_off_after_a_tool_is_reported_and_not_repeated(
    bot: Bot,
) -> None:
    bot.agent = 'asks'
    async with bot.running(crashed := Model(asks('Which one?'))) as first:
        await save(first)
        await come_due(first)
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await bot.heard(1)
        await first.die()
        await execute(first, _LAPSE)
        async with bot.running(idle := Model()) as second:
            assert (await bot.heard(2))[1][0] == _MIDWAY
            await ended(second, 'failed')
    assert idle.requests == []


async def test_a_check_cut_off_after_its_answer_is_not_answered_twice(
    bot: Bot,
) -> None:
    async with bot.running(Model(says('It arrived.'))) as first:
        await save(first)
        await come_due(first)
        await bot.heard(1)
        await ended(first, 'succeeded')
    async with bot.running(idle := Model()) as second:
        await execute(second, _REOPEN)
        await ended(second, 'succeeded')
        await asyncio.sleep(0.5)
    assert (len(bot.sent), idle.requests) == (1, [])


async def test_a_stopping_process_hands_its_check_over_at_once(bot: Bot) -> None:
    async with bot.running(leaving := Model()) as first:
        await save(first)
        await come_due(first)
        await asyncio.wait_for(leaving.stuck.wait(), 8)
    async with bot.running(Model(says('It arrived.'))) as second:
        assert await bot.heard(1) == [('It arrived.', None)]
        await ended(second, 'succeeded')


async def test_a_check_that_keeps_failing_is_reported_once(bot: Bot) -> None:
    async with bot.running(model := Broken()) as process:
        await save(process)
        await come_due(process)
        assert await bot.heard(1) == [(_FAILED, None)]
        await ended(process, 'failed')
        await asyncio.sleep(0.5)
    assert (len(bot.sent), len(model.requests)) == (1, 3)


async def test_a_check_still_under_way_is_not_started_again(bot: Bot) -> None:
    async with bot.running(model := Watcher()) as process:
        await save(process)
        await come_due(process)
        await asyncio.wait_for(model.stuck.wait(), 8)
        await come_due(process)
        assert len(await process.runs()) == 1
        model.free.set()
        await ended(process, 'succeeded')
        await come_due(process)
        await ended(process, 'succeeded', 'succeeded')


async def test_a_cancelled_check_stops_and_posts_nothing(bot: Bot) -> None:
    async with bot.running(model := Watcher()) as process:
        await save(process)
        await come_due(process)
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.command(1, '/cancel')
        await ended(process, 'cancelled')
        model.free.set()
        await asyncio.sleep(0.5)
    assert 'It arrived.' not in str(bot.sent)


async def test_a_runner_takes_a_check_and_a_chat_turn_at_once(bot: Bot) -> None:
    bot.agent = 'hands'
    async with bot.running(Model()) as process:
        await save(process)
        await come_due(process)
        await process.receive(1, 'Tidy up')
        spaces = set[str]()
        for _ in range(2):
            taken = await process.client.post(
                '/v1/attempts',
                headers={'Authorization': 'Bearer runner-key'},
                json={'executors': [_EXECUTOR], 'wait': 30},
            )
            assert taken.status_code == 201, json.dumps(taken.json())
            spaces.add(taken.json()['run']['workspace_key'].partition(':')[0])
        assert spaces == {'run', 'conv'}
