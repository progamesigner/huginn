import asyncio
import json
import socket
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, override
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import HttpUrl, JsonValue, SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from uvicorn import Config, Server

from app.contracts.channels import (
    ActionButton,
    ChannelCapabilities,
    ChannelNotifierContract,
    ChannelReplyContract,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.contracts.runs import (
    RUN_CHANNEL,
    DelegatedTurn,
    DelegatedTurnError,
    LocalRunsContract,
    RunControlContract,
    RunnerUnavailableError,
    RunOrigin,
    ScheduledTurnContract,
    TurnDelegateContract,
)
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, MCPRef, ToolRef
from app.features.agents.contracts import ToolSource, TurnServiceContract
from app.features.agents.entities import TurnRequest, TurnScope
from app.features.auth.config import (
    API_KEYS,
    ApiKeyConfig,
    ApiKeyConfigList,
    ApiKeyRunsConfig,
)
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.telegram.notifier import TelegramCapabilities
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.repositories.sessions import EventSessionRepository
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import User
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import ResponseInput
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.mcp.config import MCP_SERVERS, MCPServerConfig, MCPServerConfigList
from app.features.runs import turns
from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import (
    ADMIN,
    Run,
    RunDetail,
    RunScope,
    RunSpec,
    Schedule,
)
from app.features.runs.exceptions import (
    InvalidRunError,
    InvalidRunnerConfigError,
    RunConflictError,
)
from app.features.runs.schedules import ScheduleService, next_run
from app.features.runs.services import _summary
from app.features.runs.sources.sqlalchemy import AgentRunAttemptRecord, AgentRunRecord
from app.features.runs.supervisor import RunSupervisor
from app.features.tools.config import TOOLS, ToolConfigList
from app.features.tools.fetch.tool import FetchToolConfig
from app.features.tools.interactions.tool import (
    AskUserToolConfig,
    ProposeActionToolConfig,
    ReactToolConfig,
    ReplySegmentToolConfig,
)
from app.features.tools.registry import ToolRegistry
from app.features.tools.runs.config import RunsToolConfig
from app.features.tools.runs.tool import RunsParams, RunsTool, build_runs
from app.features.tools.schedules.runner import ScheduledTurnRunner
from app.features.tools.schedules.tool import SchedulesTool, SchedulesToolConfig
from app.features.tools.sources import ConfiguredToolSource
from app.features.triggers.callbacks import CallbackToolConfig
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDContract, GUIDManager
from lib.mcp import MCPClientContract, MCPToolInfo
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract, Timer
from tests.helpers.background import drain
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.clock import FakeClock
from tests.helpers.http_api import api_key, make_config
from tests.helpers.listening import listening
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, make_redis

pytestmark = pytest.mark.integration

_RUNNER = {'Authorization': 'Bearer runner-key'}
# NOTE: each test claims for its own executor, so runs other tests leave behind never match
# NOTE: Redis remembers a rate-limited executor for minutes, so no two sessions share names
_SESSION = uuid4().hex[:8]
_EXECUTORS = tuple(f'workstation/codex/{_SESSION}-t{index}' for index in range(75))
_MCP = {'accept': 'application/json, text/event-stream'}
_WEB = {'Authorization': 'Bearer web-key'}
_OPS = {'Authorization': 'Bearer ops-key'}
_CHAT = {'Authorization': 'Bearer chat-key'}


class Notes(ChannelNotifierContract):
    sent: list[tuple[str, str, str]]

    def __init__(self, database: DatabaseContract | None = None) -> None:
        self.database = database
        self.sent = []
        self.options = list[MessageOptions | None]()
        self.reactions = list[tuple[str, str, str, str]]()
        self.files = list[tuple[str, str, ReplyArtifact]]()
        self.edits = list[tuple[str, str, str, tuple[ActionButton, ...]]]()
        self.posted = asyncio.Event()

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
        *,
        event_id: UUID | None = None,
        thread_key: str = '',
    ) -> SentMessage | None:
        self.sent.append((channel, chat, text))
        self.options.append(options)
        external = f'msg:{len(self.sent)}'
        if self.database is not None and event_id is not None:
            from app.features.conversations.repositories.delivery import (
                DeliveryRepository,
            )

            async with self.database.transaction() as session:
                await DeliveryRepository(session, GUIDManager()).record_receipt(
                    event_id,
                    external,
                )
        self.posted.set()
        return SentMessage(external_id=external)

    @override
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        self.reactions.append((channel, chat, message_id, emoji))

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
        *,
        thread_key: str = '',
    ) -> bool:
        self.files.append((channel, chat, artifact))
        return True

    @override
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def delete(
        self,
        channel: str,
        chat: str,
        message_id: str,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
        *,
        event_id: UUID | None = None,
    ) -> None:
        self.edits.append((channel, chat, message_id, actions))


def _schema() -> dict[str, JsonValue]:
    text = {'type': 'string'}
    return {
        'type': 'object',
        'properties': {'query': text, 'agent': text, 'user': text},
        'required': ['query', 'agent', 'user'],
    }


class Memory(MCPClientContract):
    calls: list[tuple[str, str, dict[str, object]]]

    def __init__(self) -> None:
        self.calls = []

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((server, tool, dict(arguments)))
        return 'a note'

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        schema = _schema()
        return (
            MCPToolInfo('recall_memory_notes', 'Search notes', schema),
            MCPToolInfo('write_memory_note', 'Write a note', schema),
        )

    @override
    def unavailable(self) -> tuple[str, ...]:
        return ()


@dataclass
class Harness:
    service: RunServiceContract
    client: httpx2.AsyncClient
    database: DatabaseManager
    notes: Notes
    turns: TurnDelegateContract
    blobs: MemoryBlobs
    configured: ToolSource
    chats: RunControlContract
    anchors: ConversationAnchorServiceContract
    interactions: InteractionServiceContract
    app: FastAPI

    async def create(self, executor: str, kind: str = 'test', **changes: object) -> Run:
        spec = RunSpec(kind=kind, executors=(executor,), payload={})
        run, _ = await self.service.create(ADMIN, spec.model_copy(update=changes))
        return run

    async def claim(self, executor: str, wait: float = 0) -> httpx2.Response:
        return await self.client.post(
            '/v1/attempts',
            headers=_RUNNER,
            json={'executors': [executor], 'wait': wait},
        )

    async def renew(self, attempt: str, token: str) -> httpx2.Response:
        return await self.client.put(
            f'/v1/attempts/{attempt}/lease',
            headers={'Authorization': f'Bearer {token}'},
        )

    async def report(self, attempt: str, token: str, **body: object) -> httpx2.Response:
        return await self.client.put(
            f'/v1/attempts/{attempt}/result',
            headers={'Authorization': f'Bearer {token}'},
            json=body,
        )

    async def updated_at(self, id: UUID) -> datetime:
        async with self.database.transaction() as session:
            return (
                await session.scalars(
                    select(AgentRunRecord.updated_at).where(AgentRunRecord.id == id),
                )
            ).one()

    async def state(self, id: UUID) -> tuple[str, str | None, bool]:
        run = (await self.service.get(ADMIN, id)).run
        return run.status, run.error, run.finished_at is not None

    async def overdue(self, run: UUID, **values: object) -> None:
        """Push a run's running attempt past its lease or deadline, then sweep."""
        async with self.database.transaction() as session:
            await session.execute(
                update(AgentRunAttemptRecord)
                .where(
                    AgentRunAttemptRecord.agent_run_id == run,
                    AgentRunAttemptRecord.status == 'running',
                )
                .values(**values),
            )
        await self.service.sweep()


def _key(token: str, runs: ApiKeyRunsConfig | None) -> ApiKeyConfig:
    return api_key(agent='scout').model_copy(
        update={'token': SecretStr(token), 'runs': runs},
    )


def _config() -> HuginnConfig:
    config = make_config(api_key(agent='scout'))
    runner = RunnerConfig(token=SecretStr('runner-key'))
    laptop = RunnerConfig(
        token=SecretStr('laptop-key'),
    )
    keys = {
        'web': _key(
            'web-key',
            ApiKeyRunsConfig(executors=(*_EXECUTORS[6:9], *_EXECUTORS[20:])),
        ),
        'ops': _key('ops-key', ApiKeyRunsConfig(executors=())),
        'chat': _key('chat-key', None),
    }
    memory = MCPRef(
        allow=('recall_memory_notes',),
        inject={'agent': 'default'},
        bind={'user': 'handle'},
    )
    agents = config.section(AGENTS).root
    scout = agents['scout'].model_copy(update={'mcp': {'memory': memory}})
    crew = scout.model_copy(
        update={
            'tools': (
                ToolRef(name='propose'),
                ToolRef(name='ask'),
                ToolRef(name='say'),
                ToolRef(name='react'),
                ToolRef(name='runs'),
                ToolRef(name='callback'),
                ToolRef(name='fetch'),
            ),
        },
    )
    return replace(
        config,
        sections={
            **config.sections,
            AGENTS.key: type(config.section(AGENTS))(
                {**agents, 'scout': scout, 'crew': crew},
            ),
            TOOLS.key: ToolConfigList(
                {
                    'propose': ProposeActionToolConfig(kind='propose_action'),
                    'ask': AskUserToolConfig(kind='ask_user'),
                    'say': ReplySegmentToolConfig(kind='reply_segment'),
                    'react': ReactToolConfig(kind='react'),
                    'runs': RunsToolConfig(kind='runs', executors=_EXECUTORS[34:36]),
                    'callback': CallbackToolConfig(kind='create_callback'),
                    'fetch': FetchToolConfig(kind='fetch'),
                },
            ),
            MCP_SERVERS.key: MCPServerConfigList(
                {
                    'memory': MCPServerConfig(
                        transport='http',
                        url=HttpUrl('http://memory/mcp'),
                    ),
                },
            ),
            RUNNERS.key: RunnerConfigList({'workstation': runner, 'laptop': laptop}),
            API_KEYS.key: ApiKeyConfigList(keys),
        },
    )


@asynccontextmanager
async def _harness(
    database_url: str,
    mcp: MCPClientContract | None = None,
    *,
    redis: RedisContract | None = None,
    clock: ClockContract | None = None,
) -> AsyncGenerator[Harness]:
    database = DatabaseManager({None: database_url})
    notes = Notes(database)
    blobs = MemoryBlobs()
    application = build()
    with (
        application.use(DatabaseContract, database),
        application.use(BlobServiceContract, blobs),
        application.use(HuginnConfig, _config()),
        application.use(MCPClientContract, mcp or MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, redis or make_redis(FakeClient())),
        application.use(ChannelNotifierContract, notes),
        application.use(ClockContract, clock) if clock else nullcontext(),
        # NOTE: background passes lock chats, which a claim skips; tests sweep explicitly
        patch.object(RunSupervisor, '_sweep'),
        patch.object(RunSupervisor, '_dispatch'),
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
            yield Harness(
                application.resolve(RunServiceContract),
                client,
                database,
                notes,
                application.resolve(TurnDelegateContract),
                blobs,
                ConfiguredToolSource(
                    _config(),
                    application.resolve(ToolRegistry),
                    logger=make_logger(),
                ),
                application.resolve(RunControlContract),
                application.resolve(ConversationAnchorServiceContract),
                application.resolve(InteractionServiceContract),
                app,
            )


@asynccontextmanager
async def _listening(app: FastAPI) -> AsyncGenerator[int]:
    """Serve the app on a real port, where a client can hang up."""
    listener = socket.create_server(('127.0.0.1', 0))
    server = Server(Config(app, lifespan='off', log_config=None))
    serving = asyncio.create_task(server.serve([listener]))
    try:
        yield int(listener.getsockname()[1])
    finally:
        server.should_exit = True
        await serving


def _notify(token: str, text: str) -> tuple[dict[str, str], dict[str, object]]:
    call = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 'notify_user', 'arguments': {'text': text}},
    }
    return {**_MCP, 'Authorization': f'Bearer {token}'}, call


def _ids(response: httpx2.Response) -> list[str]:
    return [item['id'] for item in response.json()['data']]


@pytest.mark.usefixtures('_migrated')
async def test_an_attempt_is_claimed_renewed_lost_and_fenced(database_url: str) -> None:
    executor = _EXECUTORS[0]
    async with _harness(database_url) as h:
        run = await h.create(executor, origin=('doraemon', '42'))

        stranger = await h.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer nope'},
            json={'executors': [executor]},
        )
        foreign = await h.client.post(
            '/v1/attempts',
            headers=_RUNNER,
            json={'executors': ['otter/claude/work']},
        )
        created = await h.updated_at(run.id)
        first = await h.claim(executor)
        started = await h.updated_at(run.id)
        assert started > created
        empty = await h.claim(executor)
        assert (stranger.status_code, foreign.status_code) == (401, 403)
        assert (first.status_code, empty.status_code) == (201, 204)
        claimed = first.json()
        stale, stale_token = claimed['attempt']['id'], claimed['token']
        assert first.headers['location'] == f'/v1/attempts/{stale}'
        assert claimed['run']['id'] == str(run.id)
        assert claimed['attempt']['number'] == 1

        beat = await h.renew(stale, stale_token)
        assert beat.json()['cancelled'] is False
        assert (await h.renew(stale, 'forged')).status_code == 404

        headers, call = _notify(stale_token, 'hello from the run')
        told = await h.client.post('/v1/worker/mcp', headers=headers, json=call)
        refused = await h.client.post(
            '/v1/worker/mcp',
            headers=_notify('forged', 'x')[0],
            json=call,
        )
        assert told.json()['result']['isError'] is False
        assert h.notes.sent == [('doraemon', '42', '[System] hello from the run')]
        assert refused.status_code == 401

        await h.overdue(run.id, lease_until=func.now() - timedelta(seconds=1))
        assert await h.state(run.id) == ('queued', 'attempt 1 lost its lease', False)
        assert await h.updated_at(run.id) > started
        second = (await h.claim(executor)).json()
        fresh, fresh_token = second['attempt']['id'], second['token']
        assert second['attempt']['number'] == 2

        late_beat = await h.renew(stale, stale_token)
        late = await h.report(stale, stale_token, status='failed', error='late')
        assert (late_beat.status_code, late.status_code) == (409, 409)

        done = await h.report(fresh, fresh_token, status='succeeded', output={'ok': 1})
        again = await h.report(fresh, fresh_token, status='succeeded', output={'ok': 1})
        flipped = await h.report(fresh, fresh_token, status='failed')
        assert done.json() == {'attempt': 'succeeded', 'run': 'succeeded'}
        assert again.json() == done.json()
        assert flipped.status_code == 409
        assert (await h.service.get(ADMIN, run.id)).run.output == {'ok': 1}


@pytest.mark.usefixtures('_migrated')
async def test_every_way_a_run_ends_tells_its_chat(database_url: str) -> None:
    executor = _EXECUTORS[1]
    async with _harness(database_url) as h:
        origin = ('doraemon', '7')
        lost = await h.create(executor, 'lost', max_attempts=1, origin=origin)
        await h.claim(executor)
        await h.overdue(lost.id, lease_until=func.now() - timedelta(seconds=1))

        slow = await h.create(executor, 'slow', origin=origin)
        await h.claim(executor)
        await h.overdue(slow.id, deadline_at=func.now() - timedelta(seconds=1))

        await h.create(executor, 'broken', origin=origin)
        claimed = (await h.claim(executor)).json()
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='no PROMPT.md',
        )

        stale = await h.create(
            executor,
            'stale',
            expires_after=timedelta(seconds=-1),
            origin=origin,
        )
        await h.service.sweep()

        quiet = await h.create(executor, 'quiet', origin=origin)
        claimed = (await h.claim(executor)).json()
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        await h.create(executor, 'loud', origin=origin, notify='finish')
        claimed = (await h.claim(executor)).json()
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'summary': 'wrote the digest'},
        )

        assert await h.state(lost.id) == (
            'failed',
            'lease expired with no attempts left',
            True,
        )
        assert await h.state(slow.id) == (
            'failed',
            'attempt 1 ran past its 1800s timeout',
            True,
        )
        assert await h.state(stale.id) == (
            'failed',
            'no runner claimed it before it expired',
            True,
        )
        assert await h.state(quiet.id) == ('succeeded', None, True)
        assert [text for *_, text in h.notes.sent] == [
            '[System] Run lost failed.',
            '[System] Run slow failed.',
            '[System] Run broken failed.',
            '[System] Run stale failed.',
            '[System] Run loud finished:\n\nwrote the digest',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_renewal_never_reaches_past_the_deadline(database_url: str) -> None:
    executor = _EXECUTORS[2]
    async with _harness(database_url) as h:
        await h.create(executor, timeout_s=5)
        claimed = (await h.claim(executor)).json()
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()

        assert lease['lease_until'] == claimed['attempt']['deadline']


@pytest.mark.usefixtures('_migrated')
async def test_a_retryable_failure_queues_the_run_again(database_url: str) -> None:
    executor = _EXECUTORS[3]
    async with _harness(database_url) as h:
        run = await h.create(executor, 'quota')
        first = (await h.claim(executor)).json()
        retried = await h.report(
            first['attempt']['id'],
            first['token'],
            status='failed',
            error='quota spent',
            retry_after=0,
        )
        assert retried.json() == {'attempt': 'failed', 'run': 'queued'}

        second = (await h.claim(executor)).json()
        final = await h.report(
            second['attempt']['id'],
            second['token'],
            status='failed',
            error='quota spent',
            retry_after=0,
        )
        # NOTE: no attempts left, so a retry request is a final failure
        assert final.json() == {'attempt': 'failed', 'run': 'failed'}
        assert await h.state(run.id) == ('failed', 'quota spent', True)


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_run_finishes_when_its_attempt_ends(
    database_url: str,
) -> None:
    executor = _EXECUTORS[4]
    async with _harness(database_url) as h:
        queued = await h.create(executor, 'queued')
        await h.service.cancel(ADMIN, queued.id)
        assert await h.state(queued.id) == ('cancelled', None, True)

        reported = await h.create(executor, 'reported')
        claimed = (await h.claim(executor)).json()
        await h.service.cancel(ADMIN, reported.id)
        assert await h.state(reported.id) == ('cancelled', None, False)
        lease = await h.renew(claimed['attempt']['id'], claimed['token'])
        assert lease.json()['cancelled'] is True
        done = await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='stopped',
        )
        assert done.json() == {'attempt': 'failed', 'run': 'cancelled'}
        assert await h.state(reported.id) == ('cancelled', None, True)

        abandoned = await h.create(executor, 'abandoned')
        await h.claim(executor)
        await h.service.cancel(ADMIN, abandoned.id)
        await h.overdue(abandoned.id, lease_until=func.now() - timedelta(seconds=1))
        assert await h.state(abandoned.id) == ('cancelled', None, True)

        finished = await h.create(executor, 'finished')
        claimed = (await h.claim(executor)).json()
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        with pytest.raises(RunConflictError):
            await h.service.cancel(ADMIN, finished.id)


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_run_is_refused_everything_but_its_ending(
    database_url: str,
) -> None:
    executor, memory = _EXECUTORS[66], Memory()
    async with _harness(database_url, memory) as h:
        config = RunsToolConfig(kind='runs', executors=(executor,))
        origin = TurnScope(
            actor='identity:1',
            agent='scout',
            channel='doraemon',
            chat='66',
            handle='hanhan',
            memory_scope='hanhan',
        )
        tool = build_runs(h.service, config, origin)
        await tool.run(RunsParams(action='create', kind='research', prompt='look'))
        claimed = (await h.claim(executor)).json()
        run, token = UUID(claimed['run']['id']), claimed['token']
        attempt = f'/v1/attempts/{claimed["attempt"]["id"]}'
        blob = (
            await h.blobs.save('text/plain', b'notes', kind='document', filename='n')
        ).id
        await h.blobs.grant(blob, f'run:{run}', filename='n')
        bearer = {'Authorization': f'Bearer {token}'}

        def tools(method: str, **params: object) -> Awaitable[httpx2.Response]:
            return h.client.post(
                '/v1/worker/mcp',
                headers={**_MCP, **bearer},
                json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
            )

        async def everything(seq: int) -> dict[str, int]:
            """What each request that acts or reads with the run's token answers."""
            recall = {'name': 'recall_memory_notes', 'arguments': {'query': 'x'}}
            notify = {'name': 'notify_user', 'arguments': {'text': 'still here'}}
            schedules = {'name': 'schedules', 'arguments': {'action': 'list'}}
            answers = {
                'list': await tools('tools/list'),
                'memory': await tools('tools/call', **recall),
                'notify': await tools('tools/call', **notify),
                'schedules': await tools('tools/call', **schedules),
                'events': await h.client.post(
                    f'{attempt}/events',
                    headers=bearer,
                    json={'events': [{'seq': seq, 'event': 'progress', 'data': {}}]},
                ),
                'fetch': await h.client.get(f'{attempt}/blobs/{blob}', headers=bearer),
                'attach': await h.client.post(
                    f'{attempt}/blobs',
                    headers={**bearer, 'Content-Type': 'text/plain'},
                    content=b'made',
                ),
            }
            return {name: answer.status_code for name, answer in answers.items()}

        before = await everything(1)
        assert {status // 100 for status in before.values()} == {2}, before
        told, recalled = len(h.notes.sent), len(memory.calls)
        made = await h.blobs.granted_to(f'artifacts:{run}')

        await h.service.cancel(ADMIN, run)
        # NOTE: a runner drops an attempt that answers 404 or 409, and never reports its end
        assert await everything(2) == {
            'list': 401,
            'memory': 401,
            'notify': 401,
            'schedules': 401,
            'events': 403,
            'fetch': 403,
            'attach': 403,
        }
        assert (len(h.notes.sent), len(memory.calls)) == (told, recalled)
        assert await h.blobs.granted_to(f'artifacts:{run}') == made

        lease = await h.renew(claimed['attempt']['id'], token)
        assert (lease.status_code, lease.json()['cancelled']) == (200, True)
        done = await h.report(claimed['attempt']['id'], token, status='failed')
        assert done.json() == {'attempt': 'failed', 'run': 'cancelled'}
        assert await h.state(run) == ('cancelled', None, True)


@pytest.mark.usefixtures('_migrated')
async def test_waiters_wake_on_notify(database_url: str) -> None:
    executor = _EXECUTORS[5]
    async with _harness(database_url) as h:
        await listening(h.database, RUN_CHANNEL)
        loop = asyncio.get_running_loop()
        started = loop.time()
        claiming = asyncio.create_task(h.claim(executor, wait=20))
        await asyncio.sleep(0.5)
        run = await h.create(executor, 'wake')
        claimed = (await claiming).json()
        # NOTE: well under the 5s poll, so the NOTIFY woke it
        assert claimed['run']['id'] == str(run.id)
        assert loop.time() - started < 3

        started = loop.time()
        waiting = asyncio.create_task(h.service.get(ADMIN, run.id, wait=20))
        await asyncio.sleep(0.5)
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        detail = await waiting
        assert detail.run.status == 'succeeded'
        assert loop.time() - started < 3


@pytest.mark.usefixtures('_migrated')
async def test_a_runner_that_hung_up_claims_nothing(database_url: str) -> None:
    executor = _EXECUTORS[65]
    async with _harness(database_url) as h, _listening(h.app) as port:
        claim, polling = h.service.claim, asyncio.Event()
        answer = asyncio.get_running_loop().create_future()

        async def watched(
            runner: str,
            executors: Sequence[str],
            wait: float,
            hung_up: Callable[[], Awaitable[bool]] | None = None,
        ) -> None:
            polling.set()
            answer.set_result(await claim(runner, executors, wait, hung_up))

        body = json.dumps({'executors': [executor], 'wait': 20}).encode()
        head = (
            'POST /v1/attempts HTTP/1.1\r\nHost: huginn\r\n'
            f'Authorization: {_RUNNER["Authorization"]}\r\n'
            f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n'
        )
        with patch.object(h.service, 'claim', watched):
            _, writer = await asyncio.open_connection('127.0.0.1', port)
            writer.write(head.encode() + body)
            await asyncio.wait_for(polling.wait(), 10)
            await asyncio.sleep(0.5)
            writer.close()
            await writer.wait_closed()
            run = await h.create(executor)
            assert await asyncio.wait_for(answer, 15) is None

        assert await h.state(run.id) == ('queued', None, False)
        claimed = (await h.claim(executor)).json()
        assert (claimed['run']['id'], claimed['attempt']['number']) == (str(run.id), 1)


@pytest.mark.usefixtures('_migrated')
async def test_a_claim_is_undone_when_the_runner_hangs_up_during_it(
    database_url: str,
) -> None:
    executor = _EXECUTORS[65]
    async with _harness(database_url) as h:
        run = await h.create(executor, payload={'topic': 'ai'})
        looks = iter([False, True])

        async def hung_up() -> bool:
            return next(looks)

        assert await h.service.claim('workstation', [executor], 0, hung_up) is None
        detail = await h.service.get(ADMIN, run.id)
        assert (detail.run.status, detail.run.payload) == ('queued', {'topic': 'ai'})
        assert detail.attempts == ()
        claimed = (await h.claim(executor)).json()
        assert (claimed['run']['id'], claimed['attempt']['number']) == (str(run.id), 1)


@pytest.mark.usefixtures('_migrated')
async def test_api_keys_manage_only_their_own_runs(database_url: str) -> None:
    executor = _EXECUTORS[6]
    async with _harness(database_url) as h:
        spec = {'kind': 'digest', 'executors': [executor], 'payload': {'topic': 'ai'}}
        alice = {**_WEB, 'X-Huginn-User': 'alice'}
        keyed = {**alice, 'Idempotency-Key': 'digest-1'}
        created = await h.client.post('/v1/runs', headers=keyed, json=spec)
        replayed = await h.client.post('/v1/runs', headers=keyed, json=spec)
        clashed = await h.client.post(
            '/v1/runs',
            headers=keyed,
            json={**spec, 'payload': {'topic': 'other'}},
        )
        assert (created.status_code, replayed.status_code, clashed.status_code) == (
            201,
            200,
            409,
        )
        run = created.json()
        assert created.headers['location'] == f'/v1/runs/{run["id"]}'
        assert replayed.json()['id'] == run['id']

        bob = {**_WEB, 'X-Huginn-User': 'bob'}
        await h.client.post('/v1/runs', headers=bob, json=spec)
        await h.client.post('/v1/runs', headers=_WEB, json=spec)

        mine = await h.client.get('/v1/runs', headers=alice)
        everyone = await h.client.get('/v1/runs', headers=_WEB)
        assert _ids(mine) == [run['id']]
        assert len(_ids(everyone)) == 3
        first = await h.client.get('/v1/runs', headers=_WEB, params={'limit': 2})
        rest = await h.client.get(
            '/v1/runs',
            headers=_WEB,
            params={'limit': 2, 'cursor': first.json()['next_cursor']},
        )
        assert _ids(first) + _ids(rest) == _ids(everyone)
        assert rest.json()['next_cursor'] is None

        path = f'/v1/runs/{run["id"]}'
        assert (await h.client.get(path, headers=bob)).status_code == 404
        assert (await h.client.get(path, headers=_OPS)).status_code == 404
        assert (await h.client.get('/v1/runs', headers=_CHAT)).status_code == 403
        readonly = await h.client.post('/v1/runs', headers=_OPS, json=spec)
        unlisted = await h.client.post(
            '/v1/runs',
            headers=_WEB,
            json={**spec, 'executors': ['otter/claude/work']},
        )
        assert (readonly.status_code, unlisted.status_code) == (403, 403)

        cancelled = await h.client.put(f'{path}/cancellation', headers=alice)
        again = await h.client.put(f'{path}/cancellation', headers=alice)
        assert cancelled.json()['status'] == again.json()['status'] == 'cancelled'
        detail = (await h.client.get(path, headers=alice)).json()
        assert (detail['run']['status'], detail['attempts']) == ('cancelled', [])


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize(
    ('executor', 'payload'),
    [
        (_EXECUTORS[62], {'topic': 'ai'}),
        (_EXECUTORS[63], {'topic': 'ai', 'prompt': 'summarize'}),
    ],
)
async def test_a_retry_finds_its_run_after_a_runner_claimed_it(
    database_url: str,
    executor: str,
    payload: dict[str, str],
) -> None:
    async with _harness(database_url) as h:
        spec = {
            'kind': 'digest',
            'executors': [executor],
            'payload': payload,
            'conversation': uuid4().hex,
        }
        await h.client.post('/v1/runs', headers=_WEB, json=spec)
        earlier = (await h.claim(executor)).json()
        # NOTE: the claim puts this history into the next run's stored prompt
        await h.report(
            earlier['attempt']['id'],
            earlier['token'],
            status='succeeded',
            output={'text': 'an earlier answer'},
        )

        keyed = {**_WEB, 'Idempotency-Key': uuid4().hex}
        created = await h.client.post('/v1/runs', headers=keyed, json=spec)
        claimed = (await h.claim(executor)).json()['run']
        assert claimed['id'] == created.json()['id']
        assert claimed['payload'] != payload

        retried = await h.client.post('/v1/runs', headers=keyed, json=spec)
        assert (retried.status_code, retried.json().get('id')) == (200, claimed['id'])
        for changed in ({**payload, 'topic': 'b'}, {**payload, 'prompt': 'other'}):
            clashed = await h.client.post(
                '/v1/runs',
                headers=keyed,
                json={**spec, 'payload': changed},
            )
            assert clashed.status_code == 409


async def _upload(h: Harness) -> str:
    answer = await h.client.post(
        '/v1/blobs',
        headers=_WEB,
        files={'file': ('notes.txt', uuid4().hex.encode(), 'text/plain')},
    )
    assert answer.status_code == 201, answer.text
    return str(answer.json()['id'])


@pytest.mark.usefixtures('_migrated')
async def test_a_run_is_not_claimed_before_its_inputs_are_granted(
    database_url: str,
) -> None:
    executor = _EXECUTORS[60]
    async with _harness(database_url) as h:
        blob, grant = await _upload(h), h.blobs.grant
        early = list[int]()

        async def claimed_early(
            id: UUID,
            owner: str,
            *,
            filename: str | None = None,
            transaction: AsyncSession | None = None,
        ) -> None:
            early.append((await h.claim(executor)).status_code)
            await grant(id, owner, filename=filename, transaction=transaction)

        with patch.object(h.blobs, 'grant', claimed_early):
            created = await h.client.post(
                '/v1/runs',
                headers=_WEB,
                json={'kind': 'read', 'executors': [executor], 'inputs': [blob]},
            )
        assert (created.status_code, early) == (201, [204])
        claimed = (await h.claim(executor)).json()['run']
        assert claimed['id'] == created.json()['id']
        assert [item['blob'] for item in claimed['inputs']] == [blob]


@pytest.mark.usefixtures('_migrated')
async def test_a_claim_that_cannot_read_its_inputs_leaves_the_run_queued(
    database_url: str,
) -> None:
    executor = _EXECUTORS[60]
    async with _harness(database_url) as h:
        run = await h.create(executor, max_attempts=1)
        failure = AsyncMock(side_effect=ConnectionError('connection was closed'))
        with (
            patch.object(h.blobs, 'granted_to', failure),
            pytest.raises(ConnectionError),
        ):
            await h.service.claim('workstation', [executor], 0)
        claimed = await h.service.claim('workstation', [executor], 0)
        assert claimed is not None
        assert (claimed.run.id, claimed.attempt.number) == (run.id, 1)


@pytest.mark.usefixtures('_migrated')
async def test_a_run_whose_inputs_could_not_be_granted_is_not_queued(
    database_url: str,
) -> None:
    executor = _EXECUTORS[61]
    async with _harness(database_url) as h:
        blob = await _upload(h)
        keyed = {**_WEB, 'Idempotency-Key': uuid4().hex}
        spec = {'kind': 'read', 'executors': [executor], 'inputs': [blob]}
        with (
            patch.object(h.blobs, 'grant', side_effect=ConnectionError),
            pytest.raises(ConnectionError),
        ):
            await h.client.post('/v1/runs', headers=keyed, json=spec)
        assert (await h.claim(executor)).status_code == 204
        retried = await h.client.post('/v1/runs', headers=keyed, json=spec)
        assert retried.status_code == 201, retried.text
        claimed = (await h.claim(executor)).json()['run']
        assert [item['blob'] for item in claimed['inputs']] == [blob]


@pytest.mark.usefixtures('_migrated')
async def test_an_agent_manages_runs_in_its_own_conversation(database_url: str) -> None:
    executor = _EXECUTORS[9]
    async with _harness(database_url) as h:

        def tool(chat: str, executors: tuple[str, ...] = (executor,)) -> RunsTool:
            scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat=chat)
            config = RunsToolConfig(kind='runs', executors=executors)
            return build_runs(h.service, config, scope)

        here, there = tool('100'), tool('200')
        queued = await here.run(
            RunsParams(action='create', kind='research', prompt='read the paper'),
        )
        run_id = queued.split()[2]
        assert queued == f'Queued run {run_id} (research) for {executor}.'

        assert run_id in await here.run(RunsParams(action='list'))
        listed = await there.run(RunsParams(action='list'))
        assert listed == 'No runs from this conversation.'
        assert 'does not exist' in await there.run(RunsParams(action='get', id=run_id))
        cancel = RunsParams(action='cancel', id=run_id)
        assert 'does not exist' in await there.run(cancel)

        claimed = (await h.claim(executor)).json()['run']
        assert claimed['payload'] == {'prompt': 'read the paper'}
        assert claimed['notify'] == 'finish'
        assert (claimed['origin_channel'], claimed['origin_chat']) == (
            'doraemon',
            '100',
        )
        assert await here.run(cancel) == (
            f'Cancelled {run_id}; its remote agent is being stopped.'
        )
        refused = await tool('100', ()).run(
            RunsParams(action='create', kind='x', prompt='y'),
        )
        assert (
            refused
            == 'This agent may not queue runs. It can list, read, steer and cancel them.'
        )


@pytest.mark.usefixtures('_migrated')
async def test_a_run_must_name_a_runner_that_claims_it(database_url: str) -> None:
    application = build()
    with (
        application.use(DatabaseContract, DatabaseManager({None: database_url})),
        application.use(HuginnConfig, _config()),
        application.use(RedisContract, make_redis(FakeClient())),
    ):
        runs = application.resolve(RunServiceContract)
        spec = RunSpec(kind='dream', executors=(_EXECUTORS[10],), payload={})
        keyed = spec.model_copy(update={'idempotency_key': 'dream:test-key'})
        first, created = await runs.create(ADMIN, keyed)
        again, replayed = await runs.create(ADMIN, keyed)
        with pytest.raises(RunConflictError):
            await runs.create(
                ADMIN,
                keyed.model_copy(update={'payload': {'changed': True}}),
            )
        foreign = spec.model_copy(update={'executors': ('otter/claude/work',)})
        with pytest.raises(InvalidRunError, match='no configured runner'):
            await runs.create(ADMIN, foreign)

    assert (again.id, created, replayed) == (first.id, True, False)


async def _rpc(
    client: httpx2.AsyncClient,
    token: str,
    method: str,
    params: Mapping[str, object],
) -> dict[str, Any]:
    response = await client.post(
        '/v1/worker/mcp',
        headers={**_MCP, 'Authorization': f'Bearer {token}'},
        json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
    )
    return response.json()['result']


@pytest.mark.usefixtures('_migrated')
async def test_a_run_reaches_memory_as_the_agent_that_queued_it(
    database_url: str,
) -> None:
    executor = _EXECUTORS[12]
    memory = Memory()
    async with _harness(database_url, memory) as h:
        scope = TurnScope(
            actor='identity:1',
            agent='scout',
            channel='doraemon',
            chat='43',
            handle='hanhan',
            memory_scope='hanhan',
        )
        config = RunsToolConfig(kind='runs', executors=(executor,))
        tool = build_runs(h.service, config, scope)
        await tool.run(RunsParams(action='create', kind='research', prompt='look'))
        token = (await h.claim(executor)).json()['token']

        listed = await _rpc(h.client, token, 'tools/list', {})
        tools = {item['name']: item for item in listed['tools']}
        assert set(tools) == {'notify_user', 'schedules', 'recall_memory_notes'}
        schema = tools['recall_memory_notes']['inputSchema']
        assert set(schema['properties']) == {'query'}

        # NOTE: the model's scope arguments lose to the agent's own binding
        arguments = {'query': 'plans', 'agent': 'other', 'user': 'someone'}
        recall = {'name': 'recall_memory_notes', 'arguments': arguments}
        called = await _rpc(h.client, token, 'tools/call', recall)
        assert called['content'][0]['text'] == 'a note'
        scoped = {'query': 'plans', 'agent': 'default', 'user': 'hanhan'}
        assert memory.calls == [('memory', 'recall_memory_notes', scoped)]

        write = {'name': 'write_memory_note', 'arguments': arguments}
        hidden = await _rpc(h.client, token, 'tools/call', write)
        assert hidden['isError'] is True
        assert len(memory.calls) == 1

        await h.create(executor, origin=('doraemon', '45'))
        plain = (await h.claim(executor)).json()['token']
        bare = await _rpc(h.client, plain, 'tools/list', {})
        assert [item['name'] for item in bare['tools']] == ['notify_user']


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_runs_as_a_run_and_resumes_its_session(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = _EXECUTORS[13]
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='77')
    clock = FakeClock(datetime.now(UTC))
    async with _harness(database_url, clock=clock) as h:

        async def turn(*, resume: bool) -> DelegatedTurn:
            return await h.turns.run(
                origin,
                (executor,),
                'hello',
                instructions='be brief',
                resume=resume,
                timeout_s=30,
                claim_timeout_s=45,
            )

        async def answer(output: dict[str, str]) -> dict[str, Any]:
            claimed = (await h.claim(executor, wait=30)).json()
            await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
                output=output,
            )
            return claimed['run']

        first = asyncio.create_task(turn(resume=True))
        run = await answer({'text': 'hi', 'session': 's1'})
        assert (run['kind'], run['notify'], run['max_attempts']) == ('turn', 'none', 1)
        assert run['payload'] == {
            'prompt': 'hello',
            'input': 'hello',
            'history': '',
            'first_seq': None,
            'summary_seq': None,
            'instructions': 'be brief',
            'session': None,
            'sessions': {executor: None},
        }
        assert run['origin_scope'] == origin.model_dump(mode='json')
        assert await first == DelegatedTurn(
            text='hi',
            executor=executor,
            run_id=UUID(run['id']),
            attempt=1,
            external_session_id='s1',
        )

        resumed = asyncio.create_task(turn(resume=True))
        run = await answer({'text': 'again', 'session': 's2'})
        assert run['payload']['session'] == 's1'
        assert await resumed == DelegatedTurn(
            text='again',
            executor=executor,
            run_id=UUID(run['id']),
            attempt=1,
            external_session_id='s2',
        )

        fresh = asyncio.create_task(turn(resume=False))
        run = await answer({'text': 'new', 'session': 's3'})
        assert run['payload']['session'] is None
        await fresh

        failing = asyncio.create_task(turn(resume=True))
        claimed = (await h.claim(executor, wait=30)).json()
        assert claimed['run']['payload']['session'] == 's3'
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            output={'text': '', 'session': 's4'},
            error='out of quota',
        )
        with pytest.raises(DelegatedTurnError, match='out of quota'):
            await failing

        get = h.service.get
        expired = asyncio.Event()
        expired.set()

        async def get_until_expired(
            scope: RunScope,
            id: UUID,
            wait: float = 0,
        ) -> RunDetail:
            if wait:
                await expired.wait()
            return await get(scope, id)

        # NOTE: expire the wait explicitly while the fake clock keeps queued runs claimable.
        monkeypatch.setattr(h.service, 'get', get_until_expired)
        late = await turn(resume=True)
        assert late == DelegatedTurn(text='', ending='timeout')
        page = await h.service.list(ADMIN, kind='turn', limit=1)
        assert page.runs[0].status == 'cancelled'

        # NOTE: failed and cancelled reports preserve the last successful session
        expired.clear()
        cut = asyncio.create_task(turn(resume=True))
        claimed = (await h.claim(executor, wait=30)).json()
        assert claimed['run']['payload']['session'] == 's3'
        expired.set()
        assert await cut == DelegatedTurn(text='', ending='timeout', executor=executor)
        monkeypatch.setattr(h.service, 'get', get)
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            output={'text': '', 'session': 's5'},
            error='cancelled in Huginn',
        )
        after = asyncio.create_task(turn(resume=True))
        run = await answer({'text': 'back', 'session': 's5'})
        assert run['payload']['session'] == 's3'
        await after


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_nobody_claims_fails_after_the_claim_window(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(turns, 'CLAIM_GRACE', timedelta(0))
    origin = RunOrigin(agent='scout', actor='u', channel='doraemon', chat='78')
    clock = FakeClock(datetime.now(UTC))
    async with _harness(database_url, clock=clock) as h:
        pending = asyncio.create_task(
            h.turns.run(
                origin,
                (_EXECUTORS[14],),
                'hello',
                instructions=None,
                resume=False,
                timeout_s=600,
                claim_timeout_s=1,
            ),
        )
        for _ in range(200):
            page = await h.service.list(ADMIN, statuses=('queued',), kind='turn')
            if any(run.origin_chat == '78' for run in page.runs):
                break
            await asyncio.sleep(0.05)
        # NOTE: past the one-second claim window by the service's clock, not the wall's
        clock.instant += timedelta(seconds=2)
        await h.service.sweep()
        with pytest.raises(RunnerUnavailableError) as raised:
            await asyncio.wait_for(pending, 10)
        assert raised.value.reason == 'no runner claimed it before it expired'


@pytest.mark.usefixtures('_migrated')
async def test_only_the_runner_named_by_the_executor_prefix_may_claim(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        executor = 'workstation/codex/main'
        first = await h.create(executor, 'owned')
        second = await h.create(executor, 'owned')
        laptop = await h.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer laptop-key'},
            json={'executors': [executor]},
        )
        assert laptop.status_code == 403
        claimed = {(await h.claim(executor)).json()['run']['id'] for _ in range(2)}
        assert claimed == {str(first.id), str(second.id)}
        with pytest.raises(InvalidRunError, match='no configured runner'):
            await h.create('nobody/codex/main')


def _validate_runners(**runners: RunnerConfig) -> None:
    config = HuginnConfig(sections={RUNNERS.key: RunnerConfigList(runners)})
    assert RUNNERS.validate is not None
    RUNNERS.validate(config)


def _runner_config(token: str) -> RunnerConfig:
    return RunnerConfig(token=SecretStr(token))


def test_runner_needs_only_a_token() -> None:
    _validate_runners(skirnir=_runner_config('a'))


def test_distinct_runners_can_be_configured_without_executor_declarations() -> None:
    _validate_runners(skirnir=_runner_config('a'), laptop=_runner_config('b'))


def test_runner_tokens_must_differ() -> None:
    with pytest.raises(InvalidRunnerConfigError, match='duplicates'):
        _validate_runners(
            skirnir=_runner_config('a'),
            laptop=_runner_config('a'),
        )


@pytest.mark.parametrize(
    ('output', 'quoted'),
    [
        ({'summary': 'wrote the digest', 'text': 'long answer'}, 'wrote the digest'),
        ({'text': 'the answer', 'session': 's1'}, 'the answer'),
        ('plain', 'plain'),
        (None, ''),
    ],
)
def test_a_finish_notice_quotes_the_summary_or_the_answer(
    output: JsonValue,
    quoted: str,
) -> None:
    assert _summary(output) == quoted


class _FixedClock(ClockContract):
    def __init__(self, current: datetime) -> None:
        self.current = current

    @override
    def now(self) -> datetime:
        return self.current

    @override
    def timer(self) -> Timer:
        return Timer(lambda: 0.0)


class _RecordingTurns(TurnServiceContract):
    def __init__(self, answer: str = 'Morning briefing ready.') -> None:
        self.answer = answer
        self.requests = list[TurnRequest]()

    @override
    async def handle(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
    ) -> None:
        self.requests.append(request)
        await reply.on_text(self.answer)
        await reply.finish()


def test_next_run_skips_dst_repeated_hour() -> None:
    # America/New_York repeats 01:30 on 2026-11-01 (UTC-4 then UTC-5).
    first_occurrence = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    following = next_run('30 1 * * *', 'America/New_York', first_occurrence)
    assert following > first_occurrence
    assert following == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


@pytest.mark.usefixtures('_migrated')
async def test_schedules_dispatch_runner_runs_native_turns_and_skip_missed(
    database_url: str,
) -> None:
    clock = _FixedClock(datetime(2026, 12, 9, 0, 59, tzinfo=UTC))
    fake_turns = _RecordingTurns()
    notes = Notes()
    database = DatabaseManager({None: database_url})
    application = build()
    with (
        application.use(DatabaseContract, database),
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, _config()),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(ChannelNotifierContract, notes),
        application.use(ClockContract, clock),
    ):
        account = uuid4()
        identities = MagicMock(spec=IdentityResolutionServiceContract)
        identities.find_by_id.return_value = User(
            id=account,
            handle='han',
            display_name='Han',
            memory_scope='han-vault',
        )
        runner = ScheduledTurnRunner(
            _config,
            lambda: fake_turns,
            identities=lambda: identities,
            runs=lambda: application.resolve(LocalRunsContract),
        )
        service = ScheduleService(
            database,
            application.resolve(GUIDContract),
            clock,
            _config(),
            turns=lambda: runner,
            logger=application.resolve(Logger),
        )
        runs = application.resolve(RunServiceContract)
        turn_scope = TurnScope(
            actor='telegram:primary:7',
            agent='scout',
            channel='primary',
            chat='77',
            account=str(account),
            handle='han',
            memory_scope='han-vault',
        )

        # Native schedule tool with no runner executors allowed
        native_tool = SchedulesTool(
            service,
            SchedulesToolConfig(kind='schedules', executors=()),
            turn_scope,
        )
        native_raw = await native_tool.invoke(
            json.dumps(
                {
                    'action': 'create',
                    'cron': '0 9 * * *',
                    'timezone': 'Asia/Taipei',
                    'prompt': 'Morning briefing',
                },
            ),
        )
        assert isinstance(native_raw, str)
        created_native = Schedule.model_validate_json(native_raw)
        assert created_native.rrule == 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0'
        assert created_native.executor is None
        assert created_native.kind == 'turn'
        assert created_native.origin_scope is not None
        assert created_native.origin_scope.memory_scope == 'han-vault'

        # Runner run schedule accepts native RFC 5545 rrule directly and preserves origin_scope
        runner_tool = SchedulesTool(
            service,
            SchedulesToolConfig(kind='schedules', executors=(_EXECUTORS[0],)),
            turn_scope,
        )
        run_raw = await runner_tool.invoke(
            json.dumps(
                {
                    'action': 'create',
                    'rrule': 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0',
                    'timezone': 'Asia/Taipei',
                    'kind': 'scheduled-dream',
                    'executor': _EXECUTORS[0],
                    'prompt': 'Run weekly dream',
                },
            ),
        )
        assert isinstance(run_raw, str)
        created_run = Schedule.model_validate_json(run_raw)
        assert created_run.rrule == 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0'
        assert created_run.executor == _EXECUTORS[0]
        assert created_run.origin_scope == created_native.origin_scope

        # On-time dispatch at 09:00 Asia/Taipei (01:00 UTC)
        clock.current = datetime(2026, 12, 9, 1, 0, 10, tzinfo=UTC)
        await service.dispatch()
        with application.use(ScheduledTurnContract, runner):
            await drain(application)

        assert len(fake_turns.requests) == 1
        req = fake_turns.requests[0]
        assert (req.channel, req.chat, req.policy.agent) == ('primary', '77', 'scout')
        assert req.prompts[0].text == 'Morning briefing'
        assert req.prompts[0].memory_scope == 'han-vault'
        assert req.claim is not None
        turn = (await runs.get(ADMIN, req.claim.run)).run
        assert turn.status == 'succeeded'

        queued = await runs.list(ADMIN, kind='scheduled-dream')
        assert len(queued.runs) == 1
        assert created_run.origin_scope is not None
        assert queued.runs[0].origin_scope == created_run.origin_scope.model_copy(
            update={
                'conversation_id': None,
                'run_id': None,
                'interaction_id': None,
                'trigger_schedule_id': created_run.id,
            },
        )
        assert queued.runs[0].notify == 'finish'
        assert queued.runs[0].workspace_key == f'run:{queued.runs[0].id}'

        # Missed run (2 hours late after next day's 09:00) is skipped, never re-run
        clock.current = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
        await service.dispatch()
        assert len(fake_turns.requests) == 1
        assert len((await runs.list(ADMIN, kind='scheduled-dream')).runs) == 1

        remaining = await service.for_conversation(
            RunScope(
                creator='agent:scout',
                executors=None,
                channel='primary',
                chat='77',
            ),
        )
        assert all(
            item.next_run == datetime(2026, 12, 11, 1, 0, tzinfo=UTC)
            for item in remaining
        )

        # Delete stops future runs
        deleted = await native_tool.invoke(
            json.dumps({'action': 'delete', 'id': str(created_native.id)}),
        )
        assert isinstance(deleted, str)
        assert str(created_native.id) in deleted
        assert (
            len(
                await service.for_conversation(
                    RunScope(
                        creator='agent:scout',
                        executors=None,
                        channel='primary',
                        chat='77',
                    ),
                ),
            )
            == 1
        )


@pytest.mark.usefixtures('_migrated')
async def test_a_run_borrows_the_agents_own_chat_tools(database_url: str) -> None:
    executor = _EXECUTORS[36]
    async with _harness(database_url, Memory()) as h:
        scope = TurnScope(
            actor='identity:1',
            agent='crew',
            channel='doraemon',
            chat='44',
            handle='hanhan',
            memory_scope='hanhan',
        )
        agent = _config().section(AGENTS).root['crew']
        local = dict((await h.configured.collect(agent, scope)).tools)
        config = RunsToolConfig(kind='runs', executors=(executor,))
        tool = build_runs(h.service, config, scope)
        await tool.run(RunsParams(action='create', kind='research', prompt='look'))
        token = (await h.claim(executor)).json()['token']

        listed = await _rpc(h.client, token, 'tools/list', {})
        names = [item['name'] for item in listed['tools']]
        # NOTE: fetch stays local: a runner has its own network and shell
        assert set(names) == {
            'notify_user',
            'schedules',
            'ask',
            'say',
            'react',
            'runs',
            'callback',
            'recall_memory_notes',
        }
        assert len(names) == len(set(names))
        assert {'say', 'react', 'runs', 'callback', 'fetch'} <= set(local)
        runs = next(item for item in listed['tools'] if item['name'] == 'runs')
        assert runs['inputSchema'] == local['runs'].schema()

        called = await _rpc(
            h.client,
            token,
            'tools/call',
            {'name': 'runs', 'arguments': {'action': 'list'}},
        )
        assert called.get('isError') is not True
        say = {'name': 'say', 'arguments': {'text': 'halfway there'}}
        said = await _rpc(h.client, token, 'tools/call', say)
        assert said.get('isError') is not True
        assert h.notes.sent[-1] == ('doraemon', '44', 'halfway there')


async def _crew_origin(h: Harness) -> tuple[RunOrigin, UUID]:
    account = uuid4()
    now = datetime.now(UTC)
    async with h.database.transaction() as session:
        session.add(
            UserRecord(
                id=account,
                handle=account.hex,
                display_name='Alice',
                created_at=now,
                updated_at=now,
            ),
        )
    origin = RunOrigin(
        actor=f'user:{account}',
        account=str(account),
        agent='crew',
        channel='doraemon',
        chat=account.hex,
    )
    return origin, account


@pytest.fixture
def _inline_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        TelegramCapabilities,
        'capabilities',
        lambda _self, _channel: ChannelCapabilities(inline_buttons=True),
    )


async def _push_during_wait(h: Harness, run: Run) -> None:
    assert run.conversation_id is not None
    async with h.database.transaction() as session:
        await EventRepository(session, GUIDManager(), FakeClock()).append(
            run.conversation_id,
            [
                EventDraft(
                    author='service',
                    api_key='inventory',
                    body={'text': 'late inventory update'},
                ),
            ],
        )


async def _assert_answer_watermark(h: Harness, run: Run, interaction: UUID) -> None:
    async with h.database.session() as session:
        row = await session.get(AgentRunRecord, run.id)
        answer = await session.scalar(
            select(EventRecord).where(
                EventRecord.conversation_id == run.conversation_id,
                EventRecord.interaction_id == interaction,
                EventRecord.kind == 'answer',
            ),
        )
        assert row is not None
        assert answer is not None
        assert row.input_through_seq == answer.seq


@pytest.mark.usefixtures('_migrated', '_inline_buttons')
@pytest.mark.parametrize(('decision', 'label'), [(0, 'Approve'), (1, 'Reject')])
async def test_a_worker_proposal_waits_and_resumes_on_its_original_executor(
    database_url: str,
    decision: int,
    label: str,
) -> None:
    executor, alternate = _EXECUTORS[37 + decision], _EXECUTORS[39 + decision]
    clock = FakeClock()
    async with _harness(database_url, Memory(), clock=clock) as h:
        origin, account = await _crew_origin(h)
        run = await h.create(
            executor,
            executors=(executor, alternate),
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
            payload={'prompt': 'Prepare the report'},
            claim_timeout_s=1,
            max_attempts=1,
        )
        claimed = (await h.claim(executor)).json()
        attempt, token = claimed['attempt']['id'], claimed['token']
        listed = await _rpc(h.client, token, 'tools/list', {})
        schema = next(
            t['inputSchema'] for t in listed['tools'] if t['name'] == 'propose'
        )
        assert {'account', 'agent_run_id', 'chat'}.isdisjoint(schema['properties'])
        payload = {'report': 42, 'title': '[draft](url)'}
        result = await _rpc(
            h.client,
            token,
            'tools/call',
            {
                'name': 'propose',
                'arguments': {'prompt': 'Publish?', 'payload': payload},
            },
        )
        assert result.get('isError') is not True
        receipt = json.loads(result['content'][0]['text'])
        assert receipt['status'] == 'pending'
        assert 'token' not in result['content'][0]['text']
        assert h.notes.sent[-1][:2] == (origin.channel, origin.chat)
        options = h.notes.options[-1]
        assert options is not None
        assert [action.label for action in options.actions] == ['Approve', 'Reject']
        assert json.loads(options.blocks[0].body)['payload'] == payload
        interaction = UUID(receipt['id'])
        async with h.database.session() as session:
            proposal = await session.get(InteractionRecord, interaction)
            assert proposal is not None
            assert proposal.agent_run_id == run.id
            assert proposal.account_id == account
            assert proposal.action_payload == payload

        output = {'session': 'resume-42', 'text': 'waiting'}
        waiting = await h.report(attempt, token, status='succeeded', output=output)
        duplicate = await h.report(attempt, token, status='succeeded', output=output)
        assert waiting.json() == {
            'attempt': 'waiting_for_input',
            'run': 'waiting_for_input',
        }
        assert duplicate.json() == waiting.json()
        assert await h.state(run.id) == ('waiting_for_input', None, False)
        assert (await h.renew(attempt, token)).status_code == 409
        assert (await h.claim(executor)).status_code == 204

        await _push_during_wait(h, run)
        resolved = await h.interactions.resolve(
            interaction,
            account,
            ResponseInput(index=decision),
            channel=origin.channel,
            chat=origin.chat,
            via='button',
        )
        assert resolved.status == 'resolved'
        await h.service.sweep()
        clock.advance(timedelta(seconds=2))
        assert (await h.claim(alternate)).status_code == 204
        response = await h.claim(executor)
        assert response.status_code == 201
        resumed = response.json()
        assert resumed['run']['id'] == str(run.id)
        assert resumed['attempt']['executor'] == executor
        assert resumed['attempt']['number'] == 2
        continuation = resumed['run']['payload']
        assert continuation['session'] == 'resume-42'
        assert continuation['sessions'][executor] == 'resume-42'
        assert continuation['interaction_id'] == str(interaction)
        assert label in continuation['prompt']
        assert 'late inventory update' in continuation['prompt']
        assert 'Prepare the report' not in continuation['prompt']
        await _assert_answer_watermark(h, run, interaction)
        if decision == 1:
            assert 'do not execute' in continuation['prompt'].lower()
            assert 'approval_token' not in continuation
        done = await h.report(
            resumed['attempt']['id'],
            resumed['token'],
            status='succeeded',
            output={'text': 'Done'},
        )
        assert done.json() == {'attempt': 'succeeded', 'run': 'succeeded'}


async def _ask_background_run(
    h: Harness,
    executor: str,
    origin: RunOrigin,
) -> tuple[Run, dict[str, Any], UUID]:
    run = await h.create(
        executor,
        origin=(origin.channel, origin.chat),
        origin_scope=origin,
        payload={'prompt': 'Prepare the report'},
        max_attempts=1,
    )
    claimed = (await h.claim(executor)).json()
    result = await _rpc(
        h.client,
        claimed['token'],
        'tools/call',
        {
            'name': 'ask',
            'arguments': {'question': 'What title should I use?', 'expires_in_s': 60},
        },
    )
    assert result.get('isError') is not True
    receipt = json.loads(result['content'][0]['text'])
    assert (receipt['status'], receipt['sent']) == ('pending', True)
    return run, claimed, UUID(receipt['id'])


@pytest.mark.usefixtures('_migrated', '_inline_buttons')
@pytest.mark.parametrize('answer_early', [False, True])
async def test_a_background_question_resumes_after_a_text_answer(
    database_url: str,
    answer_early: bool,
) -> None:
    executor = _EXECUTORS[42 if answer_early else 41]
    async with _harness(database_url, Memory()) as h:
        origin, account = await _crew_origin(h)
        run, claimed, interaction = await _ask_background_run(h, executor, origin)
        await _push_during_wait(h, run)

        async def answer() -> None:
            sent = await h.interactions.get(interaction)
            assert sent.external_message_id is not None
            resolved = await h.interactions.match(
                origin.channel,
                origin.chat,
                account,
                'December inventory',
                reply_to=sent.external_message_id,
                selection=None,
            )
            assert resolved is not None
            assert (resolved.id, resolved.status, resolved.agent) == (
                interaction,
                'resolved',
                None,
            )

        if answer_early:
            await answer()
            await h.service.sweep()
            assert await h.state(run.id) == ('running', None, False)
        waiting = await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'session': 'draft-42', 'text': 'waiting'},
        )
        assert waiting.status_code == 200
        if not answer_early:
            assert await h.state(run.id) == ('waiting_for_input', None, False)
            await answer()

        await h.service.sweep()
        await h.service.sweep()
        assert run.conversation_id is not None
        async with h.database.transaction() as session:
            answer_seq = await session.scalar(
                select(EventRecord.seq).where(
                    EventRecord.interaction_id == interaction,
                    EventRecord.kind == 'answer',
                ),
            )
            assert answer_seq is not None
            await EventSessionRepository(session, GUIDManager()).write(
                run.conversation_id,
                run.agent,
                executor,
                'another-session',
                answer_seq,
            )
        response = await h.claim(executor)
        assert response.status_code == 201
        resumed = response.json()
        assert resumed['run']['id'] == str(run.id)
        assert resumed['attempt']['number'] == 2
        continuation = resumed['run']['payload']
        assert continuation['session'] == 'draft-42'
        assert continuation['interaction_id'] == str(interaction)
        assert 'December inventory' in continuation['prompt']
        assert 'late inventory update' in continuation['prompt']
        assert 'Prepare the report' not in continuation['prompt']
        await _assert_answer_watermark(h, run, interaction)
        done = await h.report(
            resumed['attempt']['id'],
            resumed['token'],
            status='succeeded',
            output={'text': 'Report ready'},
        )
        assert done.json() == {'attempt': 'succeeded', 'run': 'succeeded'}
        assert (await h.claim(executor)).status_code == 204


@pytest.mark.usefixtures('_migrated', '_inline_buttons')
@pytest.mark.parametrize(
    ('executor_index', 'end', 'status'),
    [
        (43, 'cancel_run', 'cancelled'),
        (44, 'cancel_interaction', 'cancelled'),
        (45, 'expire', 'failed'),
    ],
)
async def test_a_waiting_run_stops_when_cancelled_or_the_question_expires(
    database_url: str,
    executor_index: int,
    end: str,
    status: str,
) -> None:
    executor = _EXECUTORS[executor_index]
    clock = FakeClock()
    async with _harness(database_url, Memory(), clock=clock) as h:
        origin, _ = await _crew_origin(h)
        run, claimed, interaction = await _ask_background_run(h, executor, origin)
        await _push_during_wait(h, run)
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'session': 'draft-42', 'text': 'waiting'},
        )
        assert await h.state(run.id) == ('waiting_for_input', None, False)

        if end == 'cancel_run':
            await h.chats.cancel(origin.channel, origin.chat, run.id)
            assert (await h.interactions.get(interaction)).status == 'cancelled'
        elif end == 'cancel_interaction':
            await h.interactions.cancel_one(interaction)
        else:
            clock.advance(timedelta(seconds=61))
        await h.service.sweep()
        state, _, finished = await h.state(run.id)
        assert (state, finished) == (status, True)
        assert (await h.claim(executor)).status_code == 204


@pytest.mark.usefixtures('_migrated', '_inline_buttons')
async def test_a_worker_cannot_wait_without_reporting_a_session(
    database_url: str,
) -> None:
    executor = _EXECUTORS[46]
    async with _harness(database_url, Memory()) as h:
        origin, _ = await _crew_origin(h)
        run, claimed, interaction = await _ask_background_run(h, executor, origin)
        await _push_during_wait(h, run)
        # NOTE: a runner that lost the first answer sends the same result again
        for _ in range(2):
            answer = await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
                output={'text': 'waiting'},
            )
            assert answer.status_code == 200, answer.text
            assert answer.json() == {'attempt': 'failed', 'run': 'failed'}
        state, error, finished = await h.state(run.id)
        assert (state, finished) == ('failed', True)
        assert error is not None
        assert 'session' in error.lower()
        assert (await h.interactions.get(interaction)).status == 'cancelled'
        assert (await h.claim(executor)).status_code == 204


@pytest.mark.usefixtures('_migrated', '_inline_buttons')
async def test_a_wait_releases_the_workspace_but_keeps_its_session_private(
    database_url: str,
) -> None:
    executor = _EXECUTORS[47]
    async with _harness(database_url, Memory()) as h:
        origin, account = await _crew_origin(h)
        run, claimed, question = await _ask_background_run(h, executor, origin)
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'session': 'private-session'},
        )
        other = await h.create(
            executor,
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
            resumes=True,
        )
        following = (await h.claim(executor)).json()
        assert following['run']['id'] == str(other.id)
        assert following['run']['payload']['session'] is None
        await h.report(
            following['attempt']['id'],
            following['token'],
            status='succeeded',
            output={'session': 'unrelated-session'},
        )
        await h.interactions.resolve(
            question,
            account,
            ResponseInput(text='Inventory'),
            channel=origin.channel,
            chat=origin.chat,
        )
        await asyncio.gather(h.service.sweep(), h.service.sweep())
        other_runner = await h.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer laptop-key'},
            json={'executors': [executor]},
        )
        assert other_runner.status_code == 403
        resumed = (await h.claim(executor)).json()
        assert resumed['run']['id'] == str(run.id)
        assert resumed['run']['payload']['session'] == 'private-session'


async def test_http_executor_model_survives_storage_claim_and_detail(
    database_url: str,
) -> None:
    from sqlalchemy import select

    from app.features.runs.sources.sqlalchemy import AgentRunExecutorRecord

    executor = _EXECUTORS[48]
    async with _harness(database_url) as h:
        request = {
            'kind': 'work',
            'executors': [{'executor': executor, 'model': 'opus'}],
        }
        response = await h.client.post('/v1/runs', headers=_WEB, json=request)
        assert response.status_code == 201
        run_id = response.json()['id']
        async with h.database.session() as session:
            record = await session.scalar(
                select(AgentRunExecutorRecord).where(
                    AgentRunExecutorRecord.agent_run_id == UUID(run_id),
                ),
            )
            assert record is not None
            assert record.model == 'opus'
        claimed = (await h.claim(executor)).json()
        assert claimed['run']['id'] == run_id
        assert claimed['attempt']['model'] == 'opus'
        detail = (await h.client.get(f'/v1/runs/{run_id}', headers=_WEB)).json()
        assert detail['attempts'][0]['model'] == 'opus'
