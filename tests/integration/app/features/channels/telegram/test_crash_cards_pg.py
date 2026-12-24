"""Every approval has one owner: its tool runs once, or the person is asked once to resend."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import timedelta
from functools import partial
from typing import override
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import text

from app.features.interactions.entities import ResponseInput
from lib.database import DatabaseManager
from lib.llm import CompletionChunk, CompletionRequest, ToolCallChunk
from lib.mcp import MCPToolInfo
from tests.unit.app.features.mcp.test_bridge import FakeClient

from .test_crash_recovery_pg import (
    _EXECUTOR,
    Bot,
    Model,
    Process,
    asks,
    eventually,
    says,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_SEND = 'mcp__mail__send'
_AGED = """
UPDATE interaction SET resolved_at = resolved_at - interval '6 minutes'
WHERE chat_id = (SELECT id FROM chat WHERE channel = :channel)
"""


@pytest.fixture(autouse=True)
def soon() -> Iterator[None]:
    # NOTE: longer than a press takes to reach its turn, as in production
    with patch('app.features.channels.telegram.recovery.SWEEP', 1):
        yield


class Mail(FakeClient):
    """A mail server that can hang like a call a crash interrupts."""

    def __init__(self) -> None:
        super().__init__()
        self.hangs = False
        self.reached = asyncio.Event()

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        schema = dict[str, JsonValue](type='object', properties={'to': {}})
        return (MCPToolInfo('send', 'Send mail', schema),)

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        told = await super().call_tool(server, tool, arguments)
        self.reached.set()
        if self.hangs:
            await asyncio.Event().wait()
        return told


class Down(Model):
    """Refuses every call once its rounds are played, like a provider that is down."""

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        if not self.rounds:
            raise ConnectionError('the model is down')
        async for chunk in super().stream(request):
            yield chunk


def sends() -> tuple[CompletionChunk, ...]:
    call = f'call-{uuid4().hex}'
    return (ToolCallChunk(index=0, id=call, name=_SEND, arguments='{"to": "a@b"}'),)


async def linked(bot: Bot) -> None:
    """Tie the person on Telegram to an account, as only an account may approve."""
    database, account = DatabaseManager({None: bot.database_url}), uuid4()
    async with database.transaction() as session:
        await session.execute(
            text(
                'INSERT INTO identity_account'
                ' (id, handle, display_name, created_at, updated_at)'
                " VALUES (:id, :handle, 'Han', now(), now())",
            ),
            {'id': account, 'handle': bot.name},
        )
        await session.execute(
            text(
                'INSERT INTO identity_link'
                ' (id, account_id, provider, realm, external_user_id)'
                " VALUES (:id, :account, 'telegram', :realm, '42')",
            ),
            {'id': uuid4(), 'account': account, 'realm': bot.name},
        )
    await database.dispose()


@pytest.fixture
async def bot(database_url: str, redis_url: str) -> Bot:
    bot = Bot(database_url, redis_url, 'mails', mcp=Mail())
    await linked(bot)
    return bot


def mailed(bot: Bot) -> int:
    assert isinstance(bot.mcp, Mail)
    return len(bot.mcp.calls)


def resends(bot: Bot) -> list[str | None]:
    return [quoted for told, quoted in bot.sent if 'I was restarted' in told]


async def statuses(process: Process) -> list[str]:
    async with process.database.session() as session:
        found = await session.scalars(
            text(
                'SELECT status FROM interaction WHERE chat_id ='
                ' (SELECT id FROM chat WHERE channel = :channel)'
                ' ORDER BY created_at',
            ),
            {'channel': process.bot.name},
        )
        return list(found)


async def swept(process: Process) -> None:
    """What the interaction sweep does six minutes after the press."""
    await age(process)
    await process.interactions.sweep()


async def recovered(process: Process) -> bool:
    """Look again, as the recovery does on its own until every message is settled."""
    await process.recovery.recover()
    return await process.settled()


async def age(process: Process) -> None:
    async with process.database.transaction() as session:
        await session.execute(text(_AGED), {'channel': process.bot.name})


async def opened(bot: Bot, process: Process, *, hung: Model | None = None) -> None:
    # NOTE: at this test's pace it would take up a press that is still on its way
    await process.recovery.dispose()
    await process.receive(1, 'Mail Ann')
    await bot.heard(1)
    assert bot.buttons
    if hung is not None:
        await asyncio.wait_for(hung.stuck.wait(), 8)


async def test_a_card_left_open_by_a_crash_asks_once_and_runs_nothing(
    bot: Bot,
) -> None:
    async with bot.running(crashed := Model(sends())) as first:
        await opened(bot, first, hung=crashed)
        await first.die()
        async with bot.running(idle := Model()) as second:
            await bot.heard(2)
            await second.press(2, 9001)
            await eventually(second.settled)
            await swept(second)
            await asyncio.sleep(1)
            assert await statuses(second) == ['cancelled']
    assert (resends(bot), mailed(bot), idle.requests) == (['1'], 0, [])
    assert any('no longer valid' in hint for hint in bot.hints)


async def test_a_press_that_beats_the_recovery_owns_the_answer(bot: Bot) -> None:
    async with bot.running(crashed := Model(sends())) as first:
        await opened(bot, first, hung=crashed)
        await first.die()
        # NOTE: its first look only finds the message; `recovered` looks again
        with patch('app.features.channels.telegram.recovery.SWEEP', 60):
            async with bot.running(Model(sends(), says('Sent.'))) as second:
                await second.press(2, 9001)
                await bot.heard(2)
                await eventually(partial(recovered, second))
                await asyncio.sleep(1)
                assert await statuses(second) == ['consumed']
    assert (resends(bot), mailed(bot)) == ([], 1)
    assert bot.sent[-1][0] == 'Sent.'


async def test_a_press_lost_after_the_turn_ended_well_is_carried_out(
    bot: Bot,
) -> None:
    async with bot.running(
        crashed := Model(sends(), says('Please approve.')),
    ) as first:
        await opened(bot, first)
        await bot.heard(2)
        await eventually(first.settled)
        await first.press(2, 9001)
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.die()
        async with bot.running(Model(sends(), says('Sent.'))) as second:
            await eventually(second.settled)
            assert resends(bot) == []
            await swept(second)
            await bot.heard(3)
            await second.interactions.sweep()
            await asyncio.sleep(1)
    assert (resends(bot), mailed(bot)) == ([], 1)


async def test_a_press_during_the_asking_turn_dies_with_it(bot: Bot) -> None:
    async with bot.running(crashed := Model(sends())) as first:
        await opened(bot, first, hung=crashed)
        await first.press(2, 9001)
        assert await statuses(first) == ['resolved']
        await first.die()
        async with bot.running(idle := Model()) as second:
            await bot.heard(2)
            await eventually(second.settled)
            await swept(second)
            await asyncio.sleep(1)
            assert await statuses(second) == ['cancelled']
    assert (resends(bot), mailed(bot), idle.requests) == (['1'], 0, [])


async def test_a_sweep_that_beats_the_recovery_owns_the_answer(bot: Bot) -> None:
    async with bot.running(crashed := Model(sends())) as first:
        await opened(bot, first, hung=crashed)
        await first.press(2, 9001)
        await first.die()
        await age(first)
        # NOTE: its first look only finds the message; `recovered` looks again
        with patch('app.features.channels.telegram.recovery.SWEEP', 60):
            async with bot.running(Model(sends(), says('Sent.'))) as second:
                await bot.heard(2)
                await eventually(partial(recovered, second))
                await asyncio.sleep(1)
    assert (resends(bot), mailed(bot)) == ([], 1)


@pytest.mark.parametrize('pressed', [False, True])
async def test_a_runners_card_dies_with_the_turn_around_it(
    bot: Bot,
    pressed: bool,
) -> None:
    bot.agent = 'hands'
    async with bot.running(Model()) as first:
        await first.receive(1, 'Mail Ann')
        taken = await first.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer runner-key'},
            json={'executors': [_EXECUTOR], 'wait': 30},
        )
        held = taken.json()
        token = {'Authorization': f'Bearer {held["token"]}'}
        plan = {'action': 'create', 'cron': '0 9 * * *', 'prompt': 'Drink water'}
        call = {'name': 'planner', 'arguments': {**plan, 'timezone': 'Asia/Taipei'}}
        told = await first.client.post(
            '/v1/worker/mcp',
            headers={**token, 'Accept': 'application/json, text/event-stream'},
            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': call},
        )
        assert 'has not run' in told.text, told.text
        await bot.heard(1)
        if pressed:
            await first.press(2, 9001)
        await first.die()
        with patch('app.features.channels.telegram.recovery.SWEEP', 1):
            async with bot.running(Model()) as second:
                done = await second.client.put(
                    f'/v1/attempts/{held["attempt"]["id"]}/result',
                    headers=token,
                    json={'status': 'succeeded', 'output': {'text': 'Please approve.'}},
                )
                assert done.status_code == 200
                await bot.heard(2)
                if not pressed:
                    await second.press(2, 9001)
                await eventually(second.settled)
                await swept(second)
                await asyncio.sleep(1)
                assert await statuses(second) == ['cancelled']
                assert len(await second.runs()) == 2
                async with second.database.session() as session:
                    planned = 'SELECT count(*) FROM trigger_schedule WHERE chat_id = (SELECT id FROM chat WHERE channel = :channel)'
                    assert not await session.scalar(
                        text(planned),
                        {'channel': bot.name},
                    )
    assert (resends(bot), mailed(bot)) == (['1'], 0)


@pytest.mark.parametrize('pressed', [False, True])
async def test_an_orderly_stop_asks_once_and_runs_nothing(
    bot: Bot,
    pressed: bool,
) -> None:
    async with bot.running(crashed := Model(sends())) as first:
        await opened(bot, first, hung=crashed)
        if pressed:
            await first.press(2, 9001)
        await first.recovery.dispose()
        first.supervisor.grace = timedelta(0)
        await first.supervisor.dispose()
        assert await first.runs() == [('api', 'failed', True)]
        assert await statuses(first) == ['cancelled']
        await first.lapse()
        async with bot.running(idle := Model()) as second:
            await bot.heard(2)
            await eventually(second.settled)
            await swept(second)
            await asyncio.sleep(1)
    assert (resends(bot), mailed(bot), idle.requests) == (['1'], 0, [])


async def test_a_crash_while_the_approved_tool_runs_warns_and_never_repeats_it(
    bot: Bot,
) -> None:
    mail = bot.mcp
    assert isinstance(mail, Mail)
    async with bot.running(Model(sends(), says('Please approve.'), sends())) as first:
        await opened(bot, first)
        await bot.heard(2)
        await eventually(first.settled)
        mail.hangs = True
        await first.press(2, 9001)
        await asyncio.wait_for(mail.reached.wait(), 8)
        await first.die()
        async with bot.running(idle := Model()) as second:
            await bot.heard(3)
            await eventually(second.settled)
            await swept(second)
            await asyncio.sleep(1)
    assert 'Some actions may already be done' in bot.sent[-1][0]
    assert (len(resends(bot)), mailed(bot), idle.requests) == (1, 1, [])


async def test_a_typed_answer_lost_in_a_crash_is_not_asked_for_again(
    bot: Bot,
) -> None:
    bot.agent = 'asks'
    async with bot.running(
        crashed := Model(asks('Which city?'), says('Tell me.')),
    ) as first:
        await first.receive(1, 'Book a table')
        await bot.heard(2)
        await eventually(first.settled)
        [card] = [9001 + n for n, (told, _) in enumerate(bot.sent) if 'Which' in told]
        await first.receive(2, 'Taipei', reply_to=card)
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.die()
        async with bot.running(model := Model(says('Booked.'))) as second:
            await eventually(second.settled)
            assert resends(bot) == []
            await swept(second)
            await bot.heard(3)
            await asyncio.sleep(1)
    assert (bot.sent[-1][0], len(bot.sent), len(model.requests)) == ('Booked.', 3, 1)


async def test_the_button_of_a_delivered_question_is_answered_at_once(
    bot: Bot,
) -> None:
    bot.agent = 'asks'
    cities = [{'label': 'Taipei', 'value': 'tp'}, {'label': 'Tainan', 'value': 'tn'}]
    question = {'question': 'Which city?', 'choices': cities}
    ask = ToolCallChunk(index=0, id='1', name='ask', arguments=json.dumps(question))
    async with bot.running(
        model := Model((ask,), says('Tell me.'), says('Booked.')),
    ) as process:
        # NOTE: at this test's pace it would take up a press that is still on its way
        await process.recovery.dispose()
        await process.receive(1, 'Book a table')
        await bot.heard(2)
        await eventually(process.settled)
        [card] = bot.buttons
        await process.press(2, card)
        await bot.heard(3)
        await eventually(process.settled)
        await asyncio.sleep(1)
    assert [told for told, _ in bot.sent][2:] == ['Booked.']
    assert len(model.requests) == 3


async def test_a_press_whose_turn_fails_asks_once_and_never_runs_later(
    bot: Bot,
) -> None:
    model = Down(sends(), says('Please approve.'))
    async with bot.running(model) as process:
        await opened(bot, process)
        await bot.heard(2)
        await eventually(process.settled)
        await process.press(2, 9001)
        await bot.heard(3)
        await eventually(process.settled)
        model.rounds = [sends(), says('Sent.')]
        await swept(process)
        await asyncio.sleep(1)
        assert await statuses(process) == ['expired']
    assert mailed(bot) == 0
    assert len(bot.sent) == 3
    assert 'Please try again' in bot.sent[-1][0]


async def test_an_approval_lost_before_a_new_conversation_asks_once_to_resend(
    bot: Bot,
) -> None:
    async with bot.running(Model(sends(), says('Please approve.'))) as process:
        await opened(bot, process)
        await bot.heard(2)
        await eventually(process.settled)
        async with process.database.session() as session:
            row = await session.execute(
                text(
                    'SELECT id, account_id FROM interaction WHERE chat_id ='
                    ' (SELECT id FROM chat WHERE channel = :channel)',
                ),
                {'channel': bot.name},
            )
            card, account = row.one()
        # NOTE: resolved without a turn, as when the process stops right after the press
        await process.interactions.resolve(
            card,
            account,
            ResponseInput(index=0),
            channel=bot.name,
            chat=str(bot.chat),
            via='button',
        )
        command = {'type': 'bot_command', 'offset': 0, 'length': 4}
        person = {'id': 42, 'is_bot': False, 'first_name': 'Han'}
        await process.update(
            2,
            message={
                **process.said(2, '/new'),
                'from': person,
                'entities': [command],
            },
        )
        await bot.heard(3)
        await eventually(process.settled)
        for _ in range(3):
            await age(process)
        await process.interactions.sweep()
        await bot.heard(4)
        await process.interactions.sweep()
        await asyncio.sleep(1)
        assert await statuses(process) == ['cancelled']
    assert mailed(bot) == 0
    assert [told for told, _ in bot.sent].count(
        '[System] This card is no longer valid. Please send your request again.',
    ) == 1
    assert len(bot.sent) == 4
