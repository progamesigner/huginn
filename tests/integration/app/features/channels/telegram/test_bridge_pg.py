import asyncio
from typing import override
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from app.core.config.registry import HuginnConfig, SectionRegistry
from app.core.streaming import SIGNALS
from app.features.conversations.providers import EventDraft, EventRepository
from lib.guid import GUIDManager
from lib.temporal import ClockManager

from . import test_crash_recovery_pg as recovery
from .test_crash_recovery_pg import Model, eventually, says
from .test_groups_pg import told
from .test_shared_pg import Trio, broadcast

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Bridge(Trio):
    dynamic = True

    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        keys = """
api_keys:
  web:
    token: web-key
    'agents': [scout, editor, asks]
    runs: {{executors: []}}
    messages:
      channel: {channel}
      chat: '{chat_id}'
      group_members: {{alice: 42}}
  plain:
    token: plain-key
    'agents': [scout]
"""
        keys = keys.replace('{chat_id}', str(self.chat))
        with patch.object(recovery, '_CONFIG', recovery._CONFIG + keys):
            return super().config(sections)


async def test_shared_timeline(database_url: str, redis_url: str) -> None:
    bot = Bridge(database_url, redis_url, chat=-(uuid4().int % 10**12 + 1))
    headers = {'Authorization': 'Bearer web-key', 'X-Huginn-User': 'alice'}
    target = {'channel': bot.name, 'chat': str(bot.chat), 'thread_key': '7'}
    post = {'target': target, 'text': 'web', 'respond': True, 'agent': 'editor'}
    model = Model(says('first'), says('second'), says('third'))
    async with bot.running(model) as process:
        client = process.client
        await broadcast(process, 11, '/join@ScoutBot')
        await broadcast(process, 12, '/join@EditBot')
        await broadcast(process, 13, '/verify@ScoutBot', 42)
        await broadcast(process, 14, 'ferns')
        await bot.heard(1)
        await eventually(process.settled)
        path = '/v1/conversations'
        assert (await client.get(path, headers=headers)).status_code == 403
        assert (
            await client.post('/v1/events', headers=headers, json=post)
        ).status_code == 403
        await broadcast(process, 15, '/verify@EditBot', 42)
        for user in ('bob', None):
            denied = {'Authorization': 'Bearer web-key'}
            if user:
                denied['X-Huginn-User'] = user
            assert (await client.get(path, headers=denied)).status_code == 403
        listing = await client.get(path, headers=headers)
        [segment] = listing.json()['data']
        assert segment['thread_key'] == '7'
        assert segment['preview'] is None
        path += '/' + segment['id']
        events = path + '/events'
        plain = {'Authorization': 'Bearer plain-key'}
        assert (await client.get(events, headers=plain)).status_code >= 400
        assert (await client.get(path + '/agents', headers=headers)).json()[
            'agents'
        ] == ['editor', 'scout']
        for change in ({'sensitive': True}, {'context': {'x': 1}}, {'agent': 'asks'}):
            result = await client.post(
                '/v1/events',
                headers=headers,
                json=post | change,
            )
            assert 400 <= result.status_code < 500
        retry = headers | {'Idempotency-Key': 'once'}
        accepted = await client.post('/v1/events', headers=retry, json=post)
        assert accepted.status_code == 201, accepted.text
        duplicate = await client.post('/v1/events', headers=retry, json=post)
        assert duplicate.status_code == 200
        assert duplicate.json()['event'] == accepted.json()['event']
        await bot.heard(3)
        await eventually(process.settled)
        assert 'ferns' in told(model.requests[1].messages)
        await broadcast(process, 16, 'more')
        await bot.heard(4)
        await eventually(process.settled)
        assert 'web' in told(model.requests[-1].messages)
        assert 'second' in told(model.requests[-1].messages)
        assert bot.places == [7] * 4
        assert bot.senders[2] == '/botthird-token/sendMessage'
        page = (await client.get(events, headers=headers)).json()['data']
        assert [item['content']['text'] for item in page] == [
            'ferns',
            'first',
            'web',
            'second',
            'more',
            'third',
        ]
        assert [item['seq'] for item in page] == list(range(1, 7))
        assert {item['conversation_id'] for item in page} == {segment['id']}
        url = '/v1/events/' + page[2]['id']
        assert (await client.get(url, headers=headers)).json()['receipt'][
            'delivery_status'
        ] == 'sent'
        own = (await client.get(url, headers=headers)).json()
        assert own['event']['content']['run_status'] == 'succeeded'
        assert own['run'] is None
        assert (await client.get('/v1/runs', headers=headers)).status_code == 403
        async with process.database.transaction() as session:
            hidden = await EventRepository(
                session,
                GUIDManager(),
                ClockManager(),
            ).append(
                UUID(segment['id']),
                [
                    EventDraft(
                        author='system',
                        kind='summary',
                        body={'text': 'internal'},
                    ),
                    EventDraft(
                        author='agent',
                        agent='scout',
                        body={'text': 'secret', 'sensitive': True},
                    ),
                    EventDraft(
                        author='agent',
                        agent='scout',
                        body={'text': 'draft', 'non_replay': True},
                    ),
                    EventDraft(
                        author='agent',
                        agent='asks',
                        body={'text': 'not enrolled'},
                    ),
                ],
            )
        assert (await client.get(events, headers=headers)).json()['data'] == page
        for event in hidden:
            assert (
                await client.get(f'/v1/events/{event.id}', headers=headers)
            ).status_code == 404
        with patch.object(SIGNALS, 'subscribe', wraps=SIGNALS.subscribe) as subscribe:

            async def watching() -> bool:
                return any(
                    call.args == ('conversation:' + segment['id'],)
                    for call in subscribe.call_args_list
                )

            stream = asyncio.create_task(
                client.get(
                    events,
                    headers=headers
                    | {'Accept': 'text/event-stream', 'Last-Event-ID': '5'},
                ),
            )
            await eventually(watching)
            await broadcast(process, 17, '/leave@EditBot')
            response = await asyncio.wait_for(stream, 5)
            assert 'id: 6' in response.text
            assert 'event: problem' in response.text
            assert 'secret' not in response.text
        await broadcast(process, 18, '/join@EditBot')
        for route in (events, path, url):
            assert (await client.get(route, headers=headers)).status_code == 403
        assert (
            await client.post('/v1/events', headers=retry, json=post)
        ).status_code == 403


async def test_members_can_reply_across_bots_in_the_same_topic(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Bridge(database_url, redis_url, chat=-(uuid4().int % 10**12 + 1))
    headers = {'Authorization': 'Bearer web-key', 'X-Huginn-User': 'alice'}
    async with bot.running(Model(says('one'), says('two'), says('three'))) as process:
        await broadcast(process, 11, '/join@ScoutBot')
        await broadcast(process, 12, '/join@EditBot')
        await broadcast(process, 13, '/verify@ScoutBot', 42)
        await broadcast(process, 14, '/verify@EditBot', 42)
        previous = {}
        for index, (suffix, text) in enumerate(
            [('', 'first'), ('third', '@EditBot second'), ('', '@ScoutBot third')],
            start=1,
        ):
            message = {
                **process.said(20 + index, text),
                'chat': {'id': bot.chat, 'type': 'supergroup'},
                'message_thread_id': 7,
                'is_topic_message': True,
                'from': {'id': 42, 'is_bot': False, 'first_name': 'Sam'},
            }
            update = {**message, 'reply_to_message': previous} if previous else message
            response = await process.client.post(
                '/webhooks/telegram',
                headers={'X-Telegram-Bot-Api-Secret-Token': bot.name + suffix},
                json={'update_id': 20 + index, 'message': update},
            )
            assert response.status_code == 200
            await bot.heard(index)
            await eventually(process.settled)
            previous = message
        path = '/v1/conversations'
        [segment] = (await process.client.get(path, headers=headers)).json()['data']
        response = await process.client.get(
            path + '/' + segment['id'] + '/events',
            headers=headers,
        )
        page = response.json()['data']
        assert len(page) == 6
        assert page[2]['reply_to_id'] == page[0]['id']
        assert page[4]['reply_to_id'] == page[2]['id']
