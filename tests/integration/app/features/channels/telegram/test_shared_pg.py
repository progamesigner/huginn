import asyncio
from typing import override
from unittest.mock import patch

import httpx2
import pytest
from sqlalchemy import select

from app.core.config.registry import HuginnConfig, SectionRegistry
from app.features.conversations.sources.sqlalchemy import EventMessageRecord
from lib.llm import FinishChunk

from . import test_crash_recovery_pg as recovery
from .test_crash_recovery_pg import Bot, Model, Process, eventually, says
from .test_groups_pg import told

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Trio(Bot):
    dynamic = False
    rounds = 0
    inherit_rounds = False

    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        self.senders = list[str]()
        config = recovery._CONFIG.replace(
            '    agent: {agent}',
            """
    agent: scout
    bot_username: ScoutBot
    shared_groups: [-4321]
  {channel}other:
    kind: telegram
    token: second-token
    secret_token: {channel}other
    agent: asks
    bot_username: AskBot
    shared_groups: [-4321]
  {channel}third:
    kind: telegram
    token: third-token
    secret_token: {channel}third
    agent: editor
    bot_username: EditBot
    shared_groups: [-4321]""",
        )
        config = config.replace(
            'agents:',
            'agents:\n  editor: {{description: edits, instructions: Edit.}}',
        )
        if self.dynamic:
            config = config.replace(
                'shared_groups: [-4321]',
                'group_owner: 41\n    group_users: [42]',
            )
        if self.rounds:
            config = config.replace(
                '    agent: scout\n    bot_username:',
                '    agent: scout\n    discussion_groups: [-4321]\n'
                f'    discussion_rounds: {self.rounds}\n    bot_username:',
            )
        if self.dynamic:
            config = config.replace('    discussion_groups: [-4321]\n', '')
        if self.inherit_rounds:
            config = config.replace(
                f'    discussion_rounds: {self.rounds}\n',
                '',
            ).replace(
                'defaults: {{model: openai/gpt-5-mini}}',
                'defaults: {{model: openai/gpt-5-mini, discussion: {{min_rounds: 2, max_rounds: 3}}}}',
            )
        with patch.object(recovery, '_CONFIG', config):
            return super().config(sections)

    @override
    async def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith('/sendMessage'):
            self.senders.append(request.url.path)
        return await super().answer(request)


async def broadcast(process: Process, number: int, body: str, user: int = 41) -> None:
    message = {
        **process.said(number, body),
        'chat': {'id': process.bot.chat, 'type': 'supergroup'},
        'from': {'id': user, 'is_bot': False, 'first_name': 'Sam'},
        'message_thread_id': 7,
        'is_topic_message': True,
        'entities': [{'type': 'bot_command', 'offset': 0, 'length': len(body)}]
        if body.startswith('/')
        else [],
    }

    async def post(suffix: str, update: int) -> None:
        result = await process.client.post(
            '/webhooks/telegram',
            headers={'X-Telegram-Bot-Api-Secret-Token': process.bot.name + suffix},
            json={'update_id': update, 'message': message},
        )
        assert result.status_code == 200
        if result.content:
            response = result.json()
            assert response['method'] == 'setMessageReaction'
            assert response['message_id'] == message['message_id']
            assert response['chat_id'] == str(process.bot.chat)

    await asyncio.gather(
        post('', number),
        post('other', number - 1),
        post('third', number - 2),
    )


async def wait_for_deliveries(process: Process, count: int) -> None:
    async def delivered() -> bool:
        async with process.database.session() as session:
            statuses = await session.scalars(
                select(EventMessageRecord.status).where(
                    EventMessageRecord.channel == process.bot.name,
                    EventMessageRecord.direction == 'out',
                ),
            )
            return list(statuses) == ['sent'] * count

    await eventually(delivered)


async def test_shared_topic(database_url: str, redis_url: str) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    async with bot.running(model := Model(says('first'), says('second'))) as process:
        await broadcast(process, 11, 'ferns')
        await bot.heard(1)
        await eventually(process.settled)
        await broadcast(process, 12, 'look @AskBot')
        await bot.heard(2)
        await eventually(process.settled)
        await broadcast(process, 13, '/help@askbot')
        await bot.heard(3)
        assert bot.sent[-1][1] == '13'
        assert len(model.requests) == 2
        assert 'ferns' in told(model.requests[-1].messages)
        assert bot.places == [7, 7, 7]
        assert bot.senders == [
            '/botbot-token/sendMessage',
            '/botsecond-token/sendMessage',
            '/botsecond-token/sendMessage',
        ]


async def test_cancel_from_second_bot_stops_the_topic(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    async with bot.running(model := Model()) as process:
        await broadcast(process, 11, 'wait')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await broadcast(process, 12, '@AskBot queued')
        await broadcast(process, 13, '/cancel@AskBot')
        await eventually(process.settled)
        assert len(model.requests) == 1
        assert len(await process.runs()) == 2


@pytest.mark.parametrize(('rounds', 'inherit'), [(0, False), (2, False), (2, True)])
async def test_shared_discussion(
    database_url: str,
    redis_url: str,
    rounds: int,
    inherit: bool,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    bot.rounds = rounds
    bot.inherit_rounds = inherit
    primary, second, third = (
        '/botbot-token/sendMessage',
        '/botsecond-token/sendMessage',
        '/botthird-token/sendMessage',
    )
    cycle = [primary, second, third]
    expected = cycle + [third] + cycle * rounds + [primary]
    answers = [f'answer {i}' for i in range(len(expected))]
    model = Model(*[(*says(text), FinishChunk(reason='stop')) for text in answers])
    async with bot.running(model) as process:
        await broadcast(process, 11, '@all topic')
        await bot.heard(3)
        await eventually(process.settled)
        assert bot.senders == cycle
        assert 'answer 0' in told(model.requests[1].messages)
        assert 'answer 1' in told(model.requests[2].messages)
        await broadcast(process, 11, '@all topic')
        await broadcast(process, 12, '@EditBot respond alone')
        await bot.heard(4)
        await eventually(process.settled)
        await broadcast(process, 13, 'ordinary topic')
        await bot.heard(len(expected))
        await eventually(process.settled)
        await broadcast(process, 13, 'ordinary topic')
        assert len(await process.runs()) == 3
        assert len(model.requests) == len(expected)
        assert bot.places == [7] * len(expected)
        assert bot.senders == expected
        assert [text for text, _ in bot.sent] == answers


async def test_slow_first_send_keeps_later_speakers_in_order(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    answers = ['first', 'second', 'third']
    model = Model(*[(*says(text), FinishChunk(reason='stop')) for text in answers])
    release = asyncio.Event()
    send = bot.answer

    async def slow(request: httpx2.Request) -> httpx2.Response:
        response = await send(request)
        if request.url.path == '/botbot-token/sendMessage':
            await release.wait()
        return response

    with patch.object(bot, 'answer', slow):
        async with bot.running(model) as process:
            try:
                await broadcast(process, 11, '@all topic')
                await bot.heard(1)
                await eventually(process.settled)
                assert len(model.requests) == 3
                assert [text for text, _ in bot.sent] == ['first']
            finally:
                release.set()
            await bot.heard(3)
            assert [text for text, _ in bot.sent] == answers


async def test_cancel_during_review_keeps_the_published_proposal(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    bot.rounds = 1
    model = Model((*says('first proposal'), FinishChunk(reason='stop')))
    async with bot.running(model) as process:
        await broadcast(process, 11, 'topic')
        await asyncio.wait_for(model.stuck.wait(), 8)
        assert (await bot.heard(1))[0][0] == 'first proposal'
        await broadcast(process, 12, '/cancel@AskBot')
        await eventually(process.settled)
        assert len(model.requests) == 2
        assert ('api', 'cancelled', True) in await process.runs()
        assert [text for text, _ in bot.sent].count('first proposal') == 1


async def test_takeover_after_a_proposal_fails_without_repeating_the_discussion(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    bot.rounds = 1
    model = Model((*says('proposal'), FinishChunk(reason='stop')))
    async with bot.running(model) as first:
        await broadcast(first, 11, 'topic')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await bot.heard(1)
        await wait_for_deliveries(first, 1)
        await first.die()
        async with bot.running(resumed := Model()) as second:
            await bot.heard(2)
            await eventually(second.settled)
            assert await second.runs() == [('api', 'failed', True)]
            assert not resumed.requests
            assert [text for text, _ in bot.sent].count('proposal') == 1


async def test_group_requires_verification_with_every_enrolled_bot(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-67543)
    bot.dynamic = True
    model = Model(
        *[
            (*says(text), FinishChunk(reason='stop'))
            for text in ('one', 'two', 'three')
        ],
    )
    async with bot.running(model) as process:
        await broadcast(process, 11, 'before enrollment')
        await broadcast(process, 12, '/join@ScoutBot')
        await broadcast(process, 13, '/join@AskBot')
        await broadcast(process, 14, '/join@EditBot', 42)
        await broadcast(process, 15, '/verify@ScoutBot', 42)
        await broadcast(process, 16, 'still blocked', 42)
        await broadcast(process, 17, '/verify@AskBot', 43)
        await broadcast(process, 18, '/verify@ScoutBot', 43)
        await broadcast(process, 19, '@all blocked', 43)
        assert not await process.runs()
        await broadcast(process, 20, '/verify@AskBot', 42)
        await broadcast(process, 21, '@all topic', 42)
        await bot.heard(2)
        await eventually(process.settled)
        await broadcast(process, 22, '@AskBot more', 42)
        await bot.heard(3)
        await eventually(process.settled)
        assert bot.senders == [
            '/botbot-token/sendMessage',
            '/botsecond-token/sendMessage',
            '/botsecond-token/sendMessage',
        ]
        assert 'one' in told(model.requests[-1].messages)
        await broadcast(process, 23, '/leave@AskBot')
        await broadcast(process, 24, '/join@AskBot')
        await broadcast(process, 25, '@all blocked again', 42)
        assert len(await process.runs()) == 2


async def test_verified_group_runs_two_rounds_in_join_order(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-67544)
    bot.dynamic = True
    bot.rounds = 2
    model = Model(
        *[(*says(f'answer {n}'), FinishChunk(reason='stop')) for n in range(7)],
    )
    async with bot.running(model) as process:
        for number, name in enumerate(('ScoutBot', 'EditBot', 'AskBot'), 11):
            await broadcast(process, number, f'/join@{name}')
        await broadcast(process, 14, 'discuss')
        await bot.heard(7)
        await eventually(process.settled)
        cycle = [
            '/botbot-token/sendMessage',
            '/botthird-token/sendMessage',
            '/botsecond-token/sendMessage',
        ]
        assert bot.senders == cycle * 2 + cycle[:1]
        assert len(await process.runs()) == 1


async def test_basic_group_message_numbers_are_local_to_each_bot(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Trio(database_url, redis_url, chat=-4321)
    answer = bot.answer

    async def local_number(request: httpx2.Request) -> httpx2.Response:
        response = await answer(request)
        if not request.url.path.endswith('/sendMessage'):
            return response
        body = response.json()
        body['result']['message_id'] = 9001
        return httpx2.Response(200, json=body)

    with patch.object(bot, 'answer', local_number):
        async with bot.running(
            model := Model(says('first'), says('second')),
        ) as process:
            for suffix, text in (('', 'ferns'), ('other', '@AskBot look')):
                message = {
                    **process.said(11, text),
                    'chat': {'id': bot.chat, 'type': 'group'},
                }
                result = await process.client.post(
                    '/webhooks/telegram',
                    headers={'X-Telegram-Bot-Api-Secret-Token': bot.name + suffix},
                    json={'update_id': 11, 'message': message},
                )
                assert result.status_code == 200
                await bot.heard(2 if suffix else 1)
                await eventually(process.settled)
            assert len(model.requests) == 2
            assert 'ferns' in told(model.requests[-1].messages)
            assert [text for text, _ in bot.sent] == ['first', 'second']
            assert await process.runs() == [('api', 'succeeded', True)] * 2

            await wait_for_deliveries(process, 2)
