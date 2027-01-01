import asyncio
import json
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, override
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.channels import conversation_lock_key
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig, SectionRegistry
from app.features.channels.telegram.inbox import TelegramInbox
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.interactions.contracts import InteractionServiceContract
from app.features.runs.contracts import ScheduleServiceContract
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from bin.server import build
from lib.concurrency import TaskSupervisor, TaskSupervisorContract
from lib.database import DatabaseContract, DatabaseManager
from lib.http import HTTPClientContract
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    LLMContract,
    TextChunk,
    ToolCallChunk,
)
from lib.mcp import MCPClientContract
from lib.redis import RedisContract, RedisManager
from lib.router import RouterContract
from tests.helpers.http import MockHTTP
from tests.unit.app.features.conversations.test_compaction_service import (
    FakeLLMContract,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_EXECUTOR = 'workstation/codex/crash'
_MIDWAY = (
    '[System] I could not finish this request. Some actions may have completed.'
    ' Please check before trying again.'
)
_CONFIG = """
version: 2
defaults: {{model: openai/gpt-5-mini}}
providers:
  openai: {{adapter: openai, api_key: unused, models: [gpt-5-mini, gpt-5-nano]}}
channels:
  {channel}:
    kind: telegram
    token: bot-token
    secret_token: {channel}
    agent: {agent}
tools:
  ask: {{kind: ask_user}}
  planner: {{kind: schedules}}
runners:
  workstation: {{token: runner-key}}
mcp_servers:
  mail: {{transport: http, url: 'https://mail.example/mcp'}}
permissions: {{rules: [{{tool: mcp__mail__send, action: ask}}, {{tool: planner, action: ask}}]}}
agents:
  scout: {{description: talks, instructions: Answer.}}
  mails: {{description: mails, instructions: Send., mcp: {{mail: {{allow: [send]}}}}}}
  asks: {{description: asks, instructions: Ask., tools: [ask]}}
  hands:
    description: works
    instructions: Work.
    use: [workstation/codex/crash]
    tools: [planner]
  chain:
    description: works
    instructions: Work.
    use: [openai/gpt-5-mini, workstation/codex/chain, openai/gpt-5-nano]
"""


class Model:
    """Plays its rounds, then hangs like the model call a crash interrupts."""

    def __init__(self, *rounds: Sequence[CompletionChunk]) -> None:
        self.rounds = list(rounds)
        self.requests = list[CompletionRequest]()
        self.stuck, self.free = asyncio.Event(), asyncio.Event()

    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        if not self.rounds:
            self.stuck.set()
            await self.free.wait()
        for chunk in self.rounds.pop(0):
            yield chunk

    async def dispose(self) -> None:
        pass


class BusyError(Exception):
    status_code = 429


class Busy(Model):
    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        raise BusyError
        yield


class Life:
    """What a process loses at once when it dies: its database, its Redis, its network."""

    def __init__(self) -> None:
        self.dead = False
        self.over = asyncio.Event()

    async def goes_on(self) -> None:
        if self.dead:
            await self.over.wait()
            raise ConnectionError('this process is dead')


class MortalDatabase(DatabaseManager):
    def __init__(self, url: str, life: Life) -> None:
        super().__init__({None: url}, session_info={'outbox_delivery': lambda _: True})
        self.life = life

    @asynccontextmanager
    @override
    async def session(self, alias: str | None = None) -> AsyncGenerator[AsyncSession]:
        await self.life.goes_on()
        async with super().session(alias) as session:
            yield session

    @asynccontextmanager
    @override
    async def transaction(
        self,
        alias: str | None = None,
    ) -> AsyncGenerator[AsyncSession]:
        await self.life.goes_on()
        async with super().transaction(alias) as session:
            yield session


class MortalRedis(RedisManager):
    def __init__(self, url: str, life: Life) -> None:
        super().__init__({None: url})
        self.life = life

    @asynccontextmanager
    @override
    async def connect(self, alias: str | None = None) -> AsyncGenerator[Redis]:
        await self.life.goes_on()
        async with super().connect(alias) as client:
            yield client


@dataclass
class Bot:
    """One Telegram bot, and all that its chats were told."""

    database_url: str
    redis_url: str
    agent: str = 'scout'
    name: str = field(default_factory=lambda: f'crash{uuid4().hex[:10]}')
    chat: int = field(default_factory=lambda: uuid4().int % 10**9)
    sent: list[tuple[str, str | None]] = field(default_factory=list)
    # NOTE: the topic each message of `sent` went to, and the topics someone deleted
    places: list[int | None] = field(default_factory=list)
    gone: set[int] = field(default_factory=set)
    told: asyncio.Condition = field(default_factory=asyncio.Condition)
    buttons: dict[int, str] = field(default_factory=dict)
    hints: list[str] = field(default_factory=list)
    mcp: MCPClientContract = field(
        default_factory=lambda: MagicMock(spec=MCPClientContract),
    )

    def config(self, sections: SectionRegistry) -> HuginnConfig:
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'huginn.yaml'
            path.write_text(
                _CONFIG.format(channel=self.name, agent=self.agent),
                encoding='utf-8',
            )
            return load_config(path, sections, environment={})

    async def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith('/answerCallbackQuery'):
            self.hints.append(json.loads(request.content).get('text', ''))
        if not request.url.path.endswith('/sendMessage'):
            return httpx2.Response(200, json={'ok': True, 'result': True})
        body = json.loads(request.content)
        async with self.told:
            quoted = body.get('reply_parameters', {}).get('message_id')
            self.sent.append((body['text'], None if quoted is None else str(quoted)))
            self.places.append(topic := body.get('message_thread_id'))
            for row in body.get('reply_markup', {}).get('inline_keyboard', [])[:1]:
                self.buttons[9000 + len(self.sent)] = row[0]['callback_data']
            self.told.notify_all()
        if topic in self.gone:
            error = 'Bad Request: message thread not found'
            refused = {'ok': False, 'error_code': 400, 'description': error}
            return httpx2.Response(400, json=refused)
        result = {
            'message_id': 9000 + len(self.sent),
            'date': 1_721_600_000,
            'chat': {'id': self.chat, 'type': 'private'},
        }
        return httpx2.Response(200, json={'ok': True, 'result': result})

    async def heard(self, count: int) -> list[tuple[str, str | None]]:
        async with asyncio.timeout(8), self.told:
            await self.told.wait_for(lambda: len(self.sent) >= count)
        return self.sent

    @asynccontextmanager
    async def running(self, model: Model) -> AsyncGenerator[Process]:
        life, outside = Life(), DatabaseManager({None: self.database_url})
        database = MortalDatabase(self.database_url, life)
        redis = MortalRedis(self.redis_url, life)

        async def telegram(request: httpx2.Request) -> httpx2.Response:
            await life.goes_on()
            return await self.answer(request)

        http = MockHTTP()
        http.post(url__startswith='https://api.telegram.org/').mock(
            side_effect=telegram,
        )
        application = build()
        with (
            application.use(DatabaseContract, database),
            application.use(RedisContract, redis),
            application.use(
                HuginnConfig,
                self.config(application.resolve(SectionRegistry)),
            ),
            application.use(HTTPClientContract, http.manager()),
            application.use(LLMContract, FakeLLMContract(model)),
            application.use(MCPClientContract, self.mcp),
        ):
            app = application.resolve(RouterContract).app
            assert isinstance(app, FastAPI)
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url='http://huginn',
                ) as client,
            ):
                supervisor = application.resolve(TaskSupervisorContract)
                assert isinstance(supervisor, TaskSupervisor)
                try:
                    yield Process(
                        self,
                        client,
                        life,
                        outside,
                        redis,
                        supervisor,
                        application.resolve(TelegramOutbox),
                        application.resolve(InteractionServiceContract),
                        application.resolve(ScheduleServiceContract),
                    )
                finally:
                    life.over.set()
                    await outside.dispose()
                    for task in supervisor.tasks:
                        task.cancel()


@dataclass
class Process:
    bot: Bot
    client: httpx2.AsyncClient
    life: Life
    # NOTE: the test's own look at the database, which outlives the process
    database: DatabaseManager
    redis: RedisManager
    supervisor: TaskSupervisor
    outbox: TelegramOutbox
    interactions: InteractionServiceContract
    schedules: ScheduleServiceContract

    async def receive(
        self,
        number: int,
        text: str,
        reply_to: int | None = None,
        topic: int | None = None,
    ) -> None:
        quoted = {'reply_to_message': self.said(reply_to)} if reply_to else {}
        person = {'id': 42, 'is_bot': False, 'first_name': 'Han'}
        place = {'message_thread_id': topic, 'is_topic_message': True} if topic else {}
        message = {**self.said(number, text), 'from': person, **quoted, **place}
        await self.update(number, message=message)

    async def command(self, number: int, text: str, topic: int | None = None) -> None:
        place = {'message_thread_id': topic, 'is_topic_message': True} if topic else {}
        entity = {'type': 'bot_command', 'offset': 0, 'length': len(text)}
        person = {'id': 42, 'is_bot': False, 'first_name': 'Han'}
        message = {**self.said(number, text), 'from': person, 'entities': [entity]}
        await self.update(number, message={**message, **place})

    async def press(self, number: int, card: int) -> None:
        query = {
            'id': f'press-{number}',
            'from': {'id': 42, 'is_bot': False, 'first_name': 'Han'},
            'chat_instance': 'x',
            'data': self.bot.buttons[card],
            'message': self.said(card),
        }
        await self.update(number, callback_query=query)

    def said(self, number: int, text: str = 'x') -> dict[str, object]:
        return {
            'message_id': number,
            'date': 1_721_600_000,
            'chat': {'id': self.bot.chat, 'type': 'private'},
            'text': text,
        }

    async def update(self, number: int, **content: object) -> None:
        answer = await self.client.post(
            '/webhooks/telegram',
            headers={'X-Telegram-Bot-Api-Secret-Token': self.bot.name},
            json={'update_id': number, **content},
        )
        assert answer.status_code == 200

    async def die(self) -> None:
        """Do no more than a dead process, until its lease on the chat has run out."""
        # NOTE: a message that waits for the chat would otherwise take it once it is free
        self.life.dead = True
        await self.lapse()
        async with self.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(
                    AgentRunRecord.created_by == f'telegram:{self.bot.name}',
                    AgentRunRecord.status == 'running',
                )
                .values(not_before_at=func.now() - timedelta(seconds=1)),
            )

    async def lapse(self) -> None:
        redis = RedisManager({None: self.bot.redis_url})
        async with redis.connect() as client:
            held = conversation_lock_key(self.bot.name, str(self.bot.chat))
            topics = held.replace(':lock', ':t:*:lock')
            await client.delete(held, *[key async for key in client.scan_iter(topics)])
        await redis.dispose()

    async def settled(self) -> bool:
        return all(ended for kind, _, ended in await self.runs() if kind == 'api')

    async def queued(self) -> bool:
        return ('api', 'queued', False) in await self.runs()

    async def delegated(self) -> bool:
        return len(await self.runs()) == 2

    async def runs(self) -> list[tuple[str, str, bool]]:
        async with self.database.session() as session:
            rows = await session.execute(
                select(
                    AgentRunRecord.runtime_kind,
                    AgentRunRecord.status,
                    AgentRunRecord.finished_at,
                )
                .where(
                    AgentRunRecord.origin_scope['channel'].as_string() == self.bot.name,
                )
                .order_by(AgentRunRecord.created_at),
            )
            return [(kind, status, ended is not None) for kind, status, ended in rows]


async def eventually(check: Callable[[], Awaitable[bool]]) -> None:
    for _ in range(80):
        if await check():
            return
        await asyncio.sleep(0.1)
    raise AssertionError('it never came true')


def says(text: str) -> tuple[CompletionChunk, ...]:
    return (TextChunk(text=text),)


def asks(question: str) -> tuple[CompletionChunk, ...]:
    arguments = json.dumps({'question': question})
    return (ToolCallChunk(index=0, id='call-1', name='ask', arguments=arguments),)


@pytest.fixture
def bot(database_url: str, redis_url: str) -> Bot:
    return Bot(database_url, redis_url)


async def test_an_unanswered_turn_resumes_once_after_the_lease_expires(
    bot: Bot,
) -> None:
    async with bot.running(crashed := Model()) as first:
        await first.receive(1, 'What is the weather?')
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.die()

        async with bot.running(resumed := Model(says('Sunny.'))) as second:
            assert await bot.heard(1) == [('Sunny.', None)]
            await eventually(second.settled)
            assert await second.runs() == [('api', 'succeeded', True)]
        assert len(resumed.requests) == 1
        assert len(bot.sent) == 1


async def test_a_message_that_waited_behind_an_interrupted_one_is_answered(
    bot: Bot,
) -> None:
    async with bot.running(crashed := Model()) as first:
        await first.receive(1, 'What is the weather?')
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        await first.receive(2, 'And tomorrow?')
        await eventually(first.queued)
        await first.die()

        async with bot.running(model := Model(says('Sunny.'), says('Rain.'))):
            assert await bot.heard(2) == [('Sunny.', None), ('Rain.', None)]
            await asyncio.sleep(1)
        assert (len(bot.sent), len(model.requests)) == (2, 2)


async def test_an_answered_message_is_left_alone(bot: Bot) -> None:
    with patch.object(TelegramInbox, 'settle', AsyncMock()):
        async with bot.running(Model(says('Sunny.'))) as first:
            await first.receive(1, 'What is the weather?')
            assert await bot.heard(1) == [('Sunny.', None)]
            await first.die()
    async with bot.running(idle := Model()) as second:
        await eventually(second.settled)
    assert (len(bot.sent), idle.requests) == (1, [])


async def test_a_message_still_being_answered_is_left_alone(bot: Bot) -> None:
    async with (
        bot.running(slow := Model()) as first,
        bot.running(slow),
    ):
        await first.receive(1, 'What is the weather?')
        await asyncio.wait_for(slow.stuck.wait(), 8)
        await asyncio.sleep(1)
        assert not bot.sent
        assert len(slow.requests) == 1
        slow.rounds.append(says('Sunny.'))
        slow.free.set()
        assert await bot.heard(1) == [('Sunny.', None)]


async def test_a_turn_that_lost_its_lock_still_answers_alone(bot: Bot) -> None:
    async with bot.running(slow := Model()) as process:
        await process.receive(1, 'What is the weather?')
        await asyncio.wait_for(slow.stuck.wait(), 8)
        await process.lapse()
        await asyncio.sleep(1)
        assert bot.sent == []
        slow.rounds.append(says('Sunny.'))
        slow.free.set()
        assert await bot.heard(1) == [('Sunny.', None)]
        await eventually(process.settled)
    assert len(bot.sent) == 1


async def test_a_message_the_previous_release_answered_stays_answered(
    bot: Bot,
) -> None:
    async with bot.running(idle := Model()) as process:
        async with process.redis.connect() as client:
            await client.set(f'telegram:{bot.name}:1', b'1')
        await process.receive(1, 'What is the weather?')
        await asyncio.sleep(1)
        assert await process.settled()
    assert (bot.sent, idle.requests) == ([], [])


async def test_a_turn_that_ran_a_tool_warns_before_a_second_try(bot: Bot) -> None:
    bot.agent = 'asks'
    async with bot.running(crashed := Model(asks('Which city?'))) as first:
        await first.receive(1, 'What is the weather?')
        await asyncio.wait_for(crashed.stuck.wait(), 8)
        assert [text for text, _ in await bot.heard(1)] == ['Which city?']
        await first.die()

        async with bot.running(Model()):
            assert (await bot.heard(2))[1] == (_MIDWAY, '1')


@pytest.mark.parametrize('claimed', [False, True])
async def test_a_runner_that_began_answers_an_interrupted_turn(
    bot: Bot,
    claimed: bool,
) -> None:
    bot.agent = 'hands'
    held = dict[str, Any]()
    async with bot.running(Model()) as first:
        await first.receive(1, 'Tidy up')
        await eventually(first.delegated)
        if claimed:
            taken = await first.client.post(
                '/v1/attempts',
                headers={'Authorization': 'Bearer runner-key'},
                json={'executors': [_EXECUTOR], 'wait': 30},
            )
            assert taken.status_code == 201
            held = taken.json()
        await first.die()

        async with bot.running(Model()) as second:
            if claimed:
                done = await second.client.put(
                    f'/v1/attempts/{held["attempt"]["id"]}/result',
                    headers={'Authorization': f'Bearer {held["token"]}'},
                    json={'status': 'succeeded', 'output': {'text': 'Tidy.'}},
                )
                assert done.json()['run'] == 'succeeded'
                await eventually(second.settled)
                assert await bot.heard(1) == [('Tidy.', None)]
                assert await second.runs() == [
                    ('api', 'succeeded', True),
                    ('runner', 'succeeded', True),
                ]
            else:

                async def retried() -> bool:
                    return await second.runs() == [
                        ('api', 'running', False),
                        ('runner', 'cancelled', True),
                        ('runner', 'queued', False),
                    ]

                await eventually(retried)
                assert not bot.sent
                await second.command(2, '/cancel')
                await eventually(second.settled)


@pytest.mark.parametrize('limited', [False, True])
async def test_a_takeover_goes_on_at_the_runner_the_chain_had_reached(
    bot: Bot,
    limited: bool,
) -> None:
    bot.agent = 'chain'
    async with bot.running(Busy()) as first:
        await first.receive(1, 'Tidy up')
        await eventually(first.delegated)
        taken = await first.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer runner-key'},
            json={'executors': ['workstation/codex/chain'], 'wait': 30},
        )
        held = taken.json()
        await first.die()

        async with bot.running(model := Model(says('By the API.'))) as second:
            await asyncio.sleep(1)
            assert (bot.sent, model.requests) == ([], [])
            await second.client.put(
                f'/v1/attempts/{held["attempt"]["id"]}/result',
                headers={'Authorization': f'Bearer {held["token"]}'},
                json={'status': 'failed', 'reason': 'rate_limited', 'retry_after': 60}
                if limited
                else {'status': 'succeeded', 'output': {'text': 'Tidy.'}},
            )
            await eventually(second.settled)
            said = [text for text, _ in await bot.heard(1 + limited)]
            assert said[-1] == ('By the API.' if limited else 'Tidy.')
            assert len(said) == 1 + limited
            assert [item.model for item in model.requests] == ['gpt-5-nano'] * limited
            assert len(await second.runs()) == 2


async def test_an_orderly_shutdown_hands_over_unanswered_input(bot: Bot) -> None:
    async with bot.running(slow := Model()) as first:
        await first.receive(1, 'What is the weather?')
        await asyncio.wait_for(slow.stuck.wait(), 8)
    async with bot.running(Model(says('Sunny.'))) as second:
        assert await bot.heard(1) == [('Sunny.', None)]
        await eventually(second.settled)
