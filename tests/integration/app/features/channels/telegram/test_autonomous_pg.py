from typing import override
from unittest.mock import patch

import pytest

from app.core.config.registry import HuginnConfig, SectionRegistry
from lib.llm import FinishChunk

from . import test_crash_recovery_pg as recovery
from .test_crash_recovery_pg import Model, eventually, says
from .test_shared_pg import Trio, broadcast

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Autonomous(Trio):
    dynamic = True
    rounds = 4

    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        config = recovery._CONFIG.replace(
            'defaults: {{model: openai/gpt-5-mini}}',
            'defaults: {{model: openai/gpt-5-mini, discussion: {{autonomous: true}}}}',
        )
        with patch.object(recovery, '_CONFIG', config):
            return super().config(sections)


async def test_unanimous_group_stops_after_handoff_and_delivers_only_public_text(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Autonomous(database_url, redis_url, chat=-67548)
    responses = ['[[next:3]]\nplan', 'change', '[[agree]]', '[[agree]]', 'final']
    model = Model(*[(*says(text), FinishChunk(reason='stop')) for text in responses])
    async with bot.running(model) as process:
        for number, name in enumerate(('ScoutBot', 'AskBot', 'EditBot'), 11):
            await broadcast(process, number, f'/join@{name}')
        await broadcast(process, 14, '@OtherBot question')
        await broadcast(process, 15, 'discuss')
        await bot.heard(3)
        await eventually(process.settled)
        await broadcast(process, 15, 'discuss')
        assert len(model.requests) == 5
        assert [text for text, _ in bot.sent] == ['plan', 'change', 'final']
        assert bot.senders == [
            '/botbot-token/sendMessage',
            '/botthird-token/sendMessage',
            '/botbot-token/sendMessage',
        ]
        assert len(await process.runs()) == 1


class SharedTimeline(Autonomous):
    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        keys = """
api_keys:
  web:
    token: web-test-key
    'agents': [scout, editor]
    runs: {{executors: []}}
    messages:
      channel: {channel}
      chat: '-67550'
      group_members: {{alice: 41}}
"""
        with patch.object(recovery, '_CONFIG', recovery._CONFIG + keys):
            return super().config(sections)


async def test_http_discussion_and_reply_all_reach_same_telegram_topic(
    database_url: str,
    redis_url: str,
) -> None:
    bot = SharedTimeline(database_url, redis_url, chat=-67550)
    headers = {'Authorization': 'Bearer web-test-key', 'X-Huginn-User': 'alice'}
    answers = ['proposal', '[[agree]]', 'conclusion', 'one', 'two']
    model = Model(*[(*says(text), FinishChunk(reason='stop')) for text in answers])
    async with bot.running(model) as process:
        await broadcast(process, 11, '/join@ScoutBot')
        await broadcast(process, 12, '/join@EditBot')
        base = {
            'target': {'channel': bot.name, 'chat': str(bot.chat), 'thread_key': '7'},
            'respond': True,
            'agent': 'scout',
        }
        client = process.client
        for options, count in [
            ({'text': 'discuss', 'discuss': True, 'rounds': 4}, 3),
            ({'text': 'everyone', 'reply_all': True}, 6),
        ]:
            response = await client.post(
                '/v1/events',
                headers=headers,
                json=base | options,
            )
            assert response.status_code == 201, response.text
            await bot.heard(count)
            await eventually(process.settled)
        listing = await client.get('/v1/conversations', headers=headers)
        [segment] = listing.json()['data']
        page = await client.get(
            f'/v1/conversations/{segment["id"]}/events',
            headers=headers,
        )
        assert [item['content']['text'] for item in page.json()['data']] == [
            'discuss',
            'proposal',
            'conclusion',
            'everyone',
            'one',
            'two',
        ]
        assert len(model.requests) == 5
        assert bot.places == [7] * 6
        assert bot.senders[-1] == '/botthird-token/sendMessage'
