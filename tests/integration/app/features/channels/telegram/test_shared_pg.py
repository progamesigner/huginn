import asyncio
from typing import override
from unittest.mock import patch

import httpx2
import pytest

from app.core.config.registry import HuginnConfig, SectionRegistry
from lib.llm import FinishChunk

from . import test_crash_recovery_pg as recovery
from .test_crash_recovery_pg import Bot, Model, Process, eventually, says
from .test_groups_pg import told

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Pair(Bot):
    discuss = False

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
    shared_groups: [-4321]""",
        )
        if self.discuss:
            config = config.replace(
                '    agent: scout\n    bot_username:',
                '    agent: scout\n    discussion_groups: [-4321]\n    bot_username:',
            )
        with patch.object(recovery, '_CONFIG', config):
            return super().config(sections)

    @override
    async def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith('/sendMessage'):
            self.senders.append(request.url.path)
        return await super().answer(request)


async def broadcast(process: Process, number: int, body: str) -> None:
    message = {
        **process.said(number, body),
        'chat': {'id': process.bot.chat, 'type': 'supergroup'},
        'from': {'id': 41, 'is_bot': False, 'first_name': 'Sam'},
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

    await asyncio.gather(post('', number), post('other', number - 1))


async def test_shared_topic(database_url: str, redis_url: str) -> None:
    bot = Pair(database_url, redis_url, chat=-4321)
    async with bot.running(model := Model(says('first'), says('second'))) as process:
        await broadcast(process, 11, 'ferns')
        await bot.heard(1)
        await eventually(process.settled)
        await broadcast(process, 12, 'look @AskBot')
        await bot.heard(2)
        await eventually(process.settled)
        await broadcast(process, 13, '/help@askbot')
        await bot.heard(3)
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
    bot = Pair(database_url, redis_url, chat=-4321)
    async with bot.running(model := Model()) as process:
        await broadcast(process, 11, 'wait')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await broadcast(process, 12, '@AskBot queued')
        await broadcast(process, 13, '/cancel@AskBot')
        await eventually(process.settled)
        assert len(model.requests) == 1
        assert len(await process.runs()) == 2


async def test_shared_discussion_reaches_both_bots_once(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Pair(database_url, redis_url, chat=-4321)
    bot.discuss = True
    async with bot.running(
        model := Model(
            *[
                (*says(text), FinishChunk(reason='stop'))
                for text in ('proposal', 'review', 'summary', 'solo')
            ],
        ),
    ) as process:
        await broadcast(process, 11, 'topic')
        await bot.heard(3)
        await eventually(process.settled)
        assert 'proposal' in told(model.requests[1].messages)
        assert 'review' in told(model.requests[2].messages)
        await broadcast(process, 11, 'topic')
        await broadcast(process, 12, '@AskBot respond alone')
        await bot.heard(4)
        await eventually(process.settled)
        assert len(model.requests) == 4
        assert bot.places == [7] * 4
        assert bot.senders == [
            '/botbot-token/sendMessage',
            '/botsecond-token/sendMessage',
            '/botbot-token/sendMessage',
            '/botsecond-token/sendMessage',
        ]


async def test_cancel_during_review_discards_the_staged_proposal(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Pair(database_url, redis_url, chat=-4321)
    bot.discuss = True
    model = Model((*says('unpublished proposal'), FinishChunk(reason='stop')))
    async with bot.running(model) as process:
        await broadcast(process, 11, 'topic')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await broadcast(process, 12, '/cancel@AskBot')
        await eventually(process.settled)
        assert len(model.requests) == 2
        assert ('api', 'cancelled', True) in await process.runs()
        assert all('unpublished proposal' not in text for text, _ in bot.sent)
