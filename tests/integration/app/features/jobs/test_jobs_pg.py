import asyncio
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, override
from unittest.mock import MagicMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import HttpUrl, JsonValue, SecretStr
from sqlalchemy import func, update

from app.contracts.channels import (
    ChannelNotifierContract,
    ChannelReplyContract,
    MessageOptions,
    SentMessage,
)
from app.contracts.jobs import (
    DelegatedTurn,
    DelegatedTurnError,
    JobOrigin,
    RunControlContract,
    RunnerUnavailableError,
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
    ApiKeyJobsConfig,
)
from app.features.blobs.contracts import BlobServiceContract
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.jobs import turns
from app.features.jobs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.jobs.contracts import JobServiceContract
from app.features.jobs.entities import ADMIN, Job, JobScope, JobSpec, Schedule
from app.features.jobs.exceptions import (
    InvalidJobError,
    InvalidRunnerConfigError,
    JobConflictError,
)
from app.features.jobs.schedules import ScheduleService, next_run
from app.features.jobs.services import _summary
from app.features.jobs.sources.sqlalchemy import AgentRunAttemptRecord
from app.features.mcp.config import MCP_SERVERS, MCPServerConfig, MCPServerConfigList
from app.features.tools.config import TOOLS, ToolConfigList
from app.features.tools.fetch.tool import FetchToolConfig
from app.features.tools.interactions.tool import ReactToolConfig, ReplySegmentToolConfig
from app.features.tools.jobs.config import JobsToolConfig
from app.features.tools.jobs.tool import JobsParams, JobsTool, build_jobs
from app.features.tools.registry import ToolRegistry
from app.features.tools.schedules.runner import ScheduledTurnRunner
from app.features.tools.schedules.tool import SchedulesTool, SchedulesToolConfig
from app.features.tools.sources import ConfiguredToolSource
from app.features.triggers.callbacks import CallbackToolConfig
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDContract
from lib.mcp import MCPClientContract, MCPToolInfo
from lib.observability import Logger
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockContract, Timer
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.messages.test_native_chat import api_key, make_config

pytestmark = pytest.mark.integration

_RUNNER = {'Authorization': 'Bearer runner-key'}
# NOTE: each test claims for its own executor, so jobs other tests leave behind never match
_EXECUTORS = tuple(f'workstation/codex/t{index}' for index in range(41))
_MCP = {'accept': 'application/json, text/event-stream'}
_WEB = {'Authorization': 'Bearer web-key'}
_OPS = {'Authorization': 'Bearer ops-key'}
_CHAT = {'Authorization': 'Bearer chat-key'}


class Notes(ChannelNotifierContract):
    sent: list[tuple[str, str, str]]

    def __init__(self) -> None:
        self.sent = []
        self.options = list[MessageOptions | None]()
        self.reactions = list[tuple[str, str, str, str]]()
        self.posted = asyncio.Event()

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
    ) -> SentMessage | None:
        self.sent.append((channel, chat, text))
        self.options.append(options)
        self.posted.set()
        return SentMessage(external_id=f'msg:{len(self.sent)}')

    @override
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        self.reactions.append((channel, chat, message_id, emoji))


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
    jobs: JobServiceContract
    client: httpx2.AsyncClient
    database: DatabaseManager
    notes: Notes
    turns: TurnDelegateContract
    blobs: MemoryBlobs
    configured: ToolSource
    runs: RunControlContract
    anchors: ConversationAnchorServiceContract

    async def create(self, executor: str, kind: str = 'test', **changes: object) -> Job:
        spec = JobSpec(kind=kind, executors=(executor,), payload={})
        job, _ = await self.jobs.create(ADMIN, spec.model_copy(update=changes))
        return job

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

    async def job(self, id: UUID) -> tuple[str, str | None, bool]:
        job = (await self.jobs.get(ADMIN, id)).run
        return job.status, job.error, job.finished_at is not None

    async def overdue(self, job: UUID, **values: object) -> None:
        """Push a job's running attempt past its lease or deadline, then sweep."""
        async with self.database.transaction() as session:
            await session.execute(
                update(AgentRunAttemptRecord)
                .where(
                    AgentRunAttemptRecord.agent_run_id == job,
                    AgentRunAttemptRecord.status == 'running',
                )
                .values(**values),
            )
        await self.jobs.sweep()


def _key(token: str, jobs: ApiKeyJobsConfig | None) -> ApiKeyConfig:
    return api_key(agent='scout').model_copy(
        update={'token': SecretStr(token), 'jobs': jobs},
    )


def _config() -> HuginnConfig:
    config = make_config(api_key(agent='scout'))
    runner = RunnerConfig(token=SecretStr('runner-key'), executors=_EXECUTORS)
    laptop = RunnerConfig(token=SecretStr('laptop-key'), executors=('dev-codex',))
    shared = runner.model_copy(update={'executors': (*_EXECUTORS, 'dev-codex')})
    keys = {
        'web': _key(
            'web-key',
            ApiKeyJobsConfig(executors=(*_EXECUTORS[6:9], *_EXECUTORS[20:])),
        ),
        'ops': _key('ops-key', ApiKeyJobsConfig()),
        'chat': _key('chat-key', None),
    }
    memory = MCPRef(
        server='memory',
        allow=('recall_memory_notes',),
        inject={'agent': 'default'},
        bind={'user': 'handle'},
    )
    agents = config.section(AGENTS).root
    scout = agents['scout'].model_copy(update={'mcp': (memory,)})
    crew = scout.model_copy(
        update={
            'tools': (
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
                    'say': ReplySegmentToolConfig(kind='reply_segment'),
                    'react': ReactToolConfig(kind='react'),
                    'runs': JobsToolConfig(kind='runs', executors=_EXECUTORS[34:36]),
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
            RUNNERS.key: RunnerConfigList({'workstation': shared, 'laptop': laptop}),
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
    notes = Notes()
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
                application.resolve(JobServiceContract),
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
            )


def _notify(token: str, text: str) -> tuple[dict[str, str], dict[str, object]]:
    call = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 'notify_user', 'arguments': {'text': text}},
    }
    return {**_MCP, 'Authorization': f'Bearer {token}'}, call


def _ids(response: httpx2.Response) -> list[str]:
    return [item['id'] for item in response.json()['runs']]


@pytest.mark.usefixtures('_migrated')
async def test_an_attempt_is_claimed_renewed_lost_and_fenced(database_url: str) -> None:
    executor = _EXECUTORS[0]
    async with _harness(database_url) as h:
        job = await h.create(executor, origin=('doraemon', '42'))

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
        first = await h.claim(executor)
        empty = await h.claim(executor)
        assert (stranger.status_code, foreign.status_code) == (401, 403)
        assert (first.status_code, empty.status_code) == (201, 204)
        claimed = first.json()
        stale, stale_token = claimed['attempt']['id'], claimed['token']
        assert first.headers['location'] == f'/v1/attempts/{stale}'
        assert claimed['run']['id'] == str(job.id)
        assert claimed['attempt']['number'] == 1

        beat = await h.renew(stale, stale_token)
        assert beat.json()['cancelled'] is False
        assert (await h.renew(stale, 'forged')).status_code == 404

        headers, call = _notify(stale_token, 'hello from the job')
        told = await h.client.post('/v1/worker/mcp', headers=headers, json=call)
        refused = await h.client.post(
            '/v1/worker/mcp',
            headers=_notify('forged', 'x')[0],
            json=call,
        )
        assert told.json()['result']['isError'] is False
        assert h.notes.sent == [('doraemon', '42', 'hello from the job')]
        assert refused.status_code == 401

        await h.overdue(job.id, lease_until=func.now() - timedelta(seconds=1))
        assert await h.job(job.id) == ('queued', 'attempt 1 lost its lease', False)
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
        assert (await h.jobs.get(ADMIN, job.id)).run.output == {'ok': 1}


@pytest.mark.usefixtures('_migrated')
async def test_every_way_a_job_ends_tells_its_chat(database_url: str) -> None:
    executor = _EXECUTORS[1]
    async with _harness(database_url) as h:
        origin = ('doraemon', '7')
        lost = await h.create(executor, 'lost', max_attempts=1, origin=origin)
        await h.claim(executor)
        await h.overdue(lost.id, lease_until=func.now() - timedelta(seconds=1))

        slow = await h.create(executor, 'slow', origin=origin)
        await h.claim(executor)
        await h.overdue(slow.id, deadline_at=func.now() - timedelta(seconds=1))

        broken = await h.create(executor, 'broken', origin=origin)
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
        await h.jobs.sweep()

        quiet = await h.create(executor, 'quiet', origin=origin)
        claimed = (await h.claim(executor)).json()
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        loud = await h.create(executor, 'loud', origin=origin, notify='finish')
        claimed = (await h.claim(executor)).json()
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='succeeded',
            output={'summary': 'wrote the digest'},
        )

        assert await h.job(lost.id) == (
            'failed',
            'lease expired with no attempts left',
            True,
        )
        assert await h.job(slow.id) == (
            'failed',
            'attempt 1 ran past its 1800s timeout',
            True,
        )
        assert await h.job(stale.id) == (
            'failed',
            'no runner claimed it before it expired',
            True,
        )
        assert await h.job(quiet.id) == ('succeeded', None, True)
        assert [text for *_, text in h.notes.sent] == [
            f'Job lost ({lost.id}) failed: lease expired with no attempts left',
            f'Job slow ({slow.id}) failed: attempt 1 ran past its 1800s timeout',
            f'Job broken ({broken.id}) failed: no PROMPT.md',
            f'Job stale ({stale.id}) failed: no runner claimed it before it expired',
            f'Job loud ({loud.id}) finished: wrote the digest',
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
async def test_a_retryable_failure_queues_the_job_again(database_url: str) -> None:
    executor = _EXECUTORS[3]
    async with _harness(database_url) as h:
        job = await h.create(executor, 'quota')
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
        assert await h.job(job.id) == ('failed', 'quota spent', True)


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_job_finishes_when_its_attempt_ends(
    database_url: str,
) -> None:
    executor = _EXECUTORS[4]
    async with _harness(database_url) as h:
        queued = await h.create(executor, 'queued')
        await h.jobs.cancel(ADMIN, queued.id)
        assert await h.job(queued.id) == ('cancelled', None, True)

        reported = await h.create(executor, 'reported')
        claimed = (await h.claim(executor)).json()
        await h.jobs.cancel(ADMIN, reported.id)
        assert await h.job(reported.id) == ('cancelled', None, False)
        lease = await h.renew(claimed['attempt']['id'], claimed['token'])
        assert lease.json()['cancelled'] is True
        done = await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='stopped',
        )
        assert done.json() == {'attempt': 'failed', 'run': 'cancelled'}
        assert await h.job(reported.id) == ('cancelled', None, True)

        abandoned = await h.create(executor, 'abandoned')
        await h.claim(executor)
        await h.jobs.cancel(ADMIN, abandoned.id)
        await h.overdue(abandoned.id, lease_until=func.now() - timedelta(seconds=1))
        assert await h.job(abandoned.id) == ('cancelled', None, True)

        finished = await h.create(executor, 'finished')
        claimed = (await h.claim(executor)).json()
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        with pytest.raises(JobConflictError):
            await h.jobs.cancel(ADMIN, finished.id)


@pytest.mark.usefixtures('_migrated')
async def test_waiters_wake_on_notify(database_url: str) -> None:
    executor = _EXECUTORS[5]
    async with _harness(database_url) as h:
        # NOTE: give the supervisor's LISTEN connection time to open
        await asyncio.sleep(0.5)
        loop = asyncio.get_running_loop()
        started = loop.time()
        claiming = asyncio.create_task(h.claim(executor, wait=20))
        await asyncio.sleep(0.5)
        job = await h.create(executor, 'wake')
        claimed = (await claiming).json()
        # NOTE: well under the 5s poll, so the NOTIFY woke it
        assert claimed['run']['id'] == str(job.id)
        assert loop.time() - started < 3

        started = loop.time()
        waiting = asyncio.create_task(h.jobs.get(ADMIN, job.id, wait=20))
        await asyncio.sleep(0.5)
        await h.report(claimed['attempt']['id'], claimed['token'], status='succeeded')
        detail = await waiting
        assert detail.run.status == 'succeeded'
        assert loop.time() - started < 3


@pytest.mark.usefixtures('_migrated')
async def test_api_keys_manage_only_their_own_jobs(database_url: str) -> None:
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
        job = created.json()
        assert created.headers['location'] == f'/v1/runs/{job["id"]}'
        assert replayed.json()['id'] == job['id']

        bob = {**_WEB, 'X-Huginn-User': 'bob'}
        await h.client.post('/v1/runs', headers=bob, json=spec)
        await h.client.post('/v1/runs', headers=_WEB, json=spec)

        mine = await h.client.get('/v1/runs', headers=alice)
        everyone = await h.client.get('/v1/runs', headers=_WEB)
        assert _ids(mine) == [job['id']]
        assert len(_ids(everyone)) == 3
        first = await h.client.get('/v1/runs', headers=_WEB, params={'limit': 2})
        rest = await h.client.get(
            '/v1/runs',
            headers=_WEB,
            params={'limit': 2, 'cursor': first.json()['next_cursor']},
        )
        assert _ids(first) + _ids(rest) == _ids(everyone)
        assert rest.json()['next_cursor'] is None

        path = f'/v1/runs/{job["id"]}'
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
async def test_an_agent_manages_jobs_in_its_own_conversation(database_url: str) -> None:
    executor = _EXECUTORS[9]
    async with _harness(database_url) as h:

        def tool(chat: str, executors: tuple[str, ...] = (executor,)) -> JobsTool:
            scope = TurnScope(actor='u', agent='scout', channel='doraemon', chat=chat)
            config = JobsToolConfig(kind='runs', executors=executors)
            return build_jobs(h.jobs, config, scope)

        here, there = tool('100'), tool('200')
        queued = await here.run(
            JobsParams(action='create', kind='research', prompt='read the paper'),
        )
        job_id = queued.split()[2]
        assert queued == f'Queued job {job_id} (research) for {executor}.'

        assert job_id in await here.run(JobsParams(action='list'))
        listed = await there.run(JobsParams(action='list'))
        assert listed == 'No jobs from this conversation.'
        assert 'does not exist' in await there.run(JobsParams(action='get', id=job_id))
        cancel = JobsParams(action='cancel', id=job_id)
        assert 'does not exist' in await there.run(cancel)

        claimed = (await h.claim(executor)).json()['run']
        assert claimed['payload'] == {'prompt': 'read the paper'}
        assert claimed['notify'] == 'finish'
        assert (claimed['origin_channel'], claimed['origin_chat']) == (
            'doraemon',
            '100',
        )
        assert await here.run(cancel) == (
            f'Cancelled {job_id}; its remote agent is being stopped.'
        )
        refused = await tool('100', ()).run(
            JobsParams(action='create', kind='x', prompt='y'),
        )
        assert (
            refused == 'This agent may not queue jobs, only list, read and cancel them.'
        )


@pytest.mark.usefixtures('_migrated')
async def test_a_job_must_name_a_runner_that_claims_it(database_url: str) -> None:
    application = build()
    with (
        application.use(DatabaseContract, DatabaseManager({None: database_url})),
        application.use(HuginnConfig, _config()),
    ):
        jobs = application.resolve(JobServiceContract)
        spec = JobSpec(kind='dream', executors=(_EXECUTORS[10],), payload={})
        keyed = spec.model_copy(update={'idempotency_key': 'dream:test-key'})
        first, created = await jobs.create(ADMIN, keyed)
        again, replayed = await jobs.create(ADMIN, keyed)
        with pytest.raises(JobConflictError):
            await jobs.create(
                ADMIN,
                keyed.model_copy(update={'payload': {'changed': True}}),
            )
        foreign = spec.model_copy(update={'executors': ('otter/claude/work',)})
        with pytest.raises(InvalidJobError, match='no configured runner'):
            await jobs.create(ADMIN, foreign)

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
async def test_a_job_reaches_memory_as_the_agent_that_queued_it(
    database_url: str,
) -> None:
    executor = _EXECUTORS[12]
    memory = Memory()
    async with _harness(database_url, memory) as h:
        scope = TurnScope(
            actor='identity:1',
            agent='scout',
            channel='doraemon',
            chat='42',
            handle='hanhan',
            memory_scope='hanhan',
        )
        config = JobsToolConfig(kind='runs', executors=(executor,))
        tool = build_jobs(h.jobs, config, scope)
        await tool.run(JobsParams(action='create', kind='research', prompt='look'))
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

        await h.create(executor, origin=('doraemon', '42'))
        plain = (await h.claim(executor)).json()['token']
        bare = await _rpc(h.client, plain, 'tools/list', {})
        assert [item['name'] for item in bare['tools']] == ['notify_user']


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_runs_as_a_job_and_resumes_its_session(
    database_url: str,
) -> None:
    executor = _EXECUTORS[13]
    origin = JobOrigin(agent='scout', actor='u', channel='doraemon', chat='77')
    async with _harness(database_url) as h:

        async def turn(*, resume: bool, timeout_s: int = 30) -> DelegatedTurn:
            return await h.turns.run(
                origin,
                (executor,),
                'hello',
                instructions='be brief',
                resume=resume,
                timeout_s=timeout_s,
                claim_timeout_s=45,
            )

        async def answer(output: dict[str, str]) -> dict[str, Any]:
            claimed = (await h.claim(executor, wait=5)).json()
            await h.report(
                claimed['attempt']['id'],
                claimed['token'],
                status='succeeded',
                output=output,
            )
            return claimed['run']

        first = asyncio.create_task(turn(resume=True))
        job = await answer({'text': 'hi', 'session': 's1'})
        assert (job['kind'], job['notify'], job['max_attempts']) == ('turn', 'none', 1)
        assert job['payload'] == {
            'prompt': 'hello',
            'instructions': 'be brief',
            'session': None,
            'sessions': {executor: None},
        }
        assert job['origin_scope'] == origin.model_dump(mode='json')
        assert await first == DelegatedTurn(text='hi', executor=executor)

        resumed = asyncio.create_task(turn(resume=True))
        job = await answer({'text': 'again', 'session': 's2'})
        assert job['payload']['session'] == 's1'
        assert await resumed == DelegatedTurn(text='again', executor=executor)

        fresh = asyncio.create_task(turn(resume=False))
        job = await answer({'text': 'new', 'session': 's3'})
        assert job['payload']['session'] is None
        await fresh

        failing = asyncio.create_task(turn(resume=True))
        claimed = (await h.claim(executor, wait=5)).json()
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

        late = await turn(resume=True, timeout_s=1)
        assert late == DelegatedTurn(text='', completed=False)
        page = await h.jobs.list(ADMIN, kind='turn', limit=1)
        assert page.runs[0].status == 'cancelled'

        # NOTE: a turn cut off mid-run still reports its session; the next turn resumes it
        cut = asyncio.create_task(turn(resume=True, timeout_s=2))
        claimed = (await h.claim(executor, wait=5)).json()
        assert claimed['run']['payload']['session'] == 's4'
        assert await cut == DelegatedTurn(text='', completed=False, executor=executor)
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            output={'text': '', 'session': 's5'},
            error='cancelled in Huginn',
        )
        after = asyncio.create_task(turn(resume=True))
        job = await answer({'text': 'back', 'session': 's5'})
        assert job['payload']['session'] == 's5'
        await after


@pytest.mark.usefixtures('_migrated')
async def test_a_delegated_turn_nobody_claims_fails_after_the_claim_window(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(turns, 'CLAIM_GRACE', timedelta(0))
    origin = JobOrigin(agent='scout', actor='u', channel='doraemon', chat='78')
    async with _harness(database_url) as h:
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
        await asyncio.sleep(1.5)
        await h.jobs.sweep()
        with pytest.raises(RunnerUnavailableError) as raised:
            await asyncio.wait_for(pending, 10)
        assert raised.value.reason == 'no runner claimed it before it expired'


@pytest.mark.usefixtures('_migrated')
async def test_any_runner_that_lists_an_executor_may_claim_its_jobs(
    database_url: str,
) -> None:
    async with _harness(database_url) as h:
        first = await h.create('dev-codex', 'opaque')
        second = await h.create('dev-codex', 'opaque')
        laptop = await h.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer laptop-key'},
            json={'executors': ['dev-codex']},
        )
        workstation = await h.claim('dev-codex')
        claimed = {laptop.json()['run']['id'], workstation.json()['run']['id']}
        assert claimed == {str(first.id), str(second.id)}

        with pytest.raises(InvalidJobError, match='no configured runner'):
            await h.create('nobody-serves-this')


def _validate_runners(**runners: RunnerConfig) -> None:
    config = HuginnConfig(sections={RUNNERS.key: RunnerConfigList(runners)})
    assert RUNNERS.validate is not None
    RUNNERS.validate(config)


def _runner_config(token: str, *executors: str) -> RunnerConfig:
    return RunnerConfig(token=SecretStr(token), executors=executors)


def test_executor_names_are_opaque_to_huginn() -> None:
    _validate_runners(
        skirnir=_runner_config('a', 'dev-codex', 'raccoon/claude/main', 'x.y'),
    )


def test_two_runners_may_serve_the_same_executor() -> None:
    _validate_runners(
        skirnir=_runner_config('a', 'dev-codex'),
        laptop=_runner_config('b', 'dev-codex'),
    )


@pytest.mark.parametrize('executor', ['', ' dev', 'dev codex'])
def test_an_executor_needs_a_name_without_spaces(executor: str) -> None:
    with pytest.raises(
        InvalidRunnerConfigError,
        match=r'runners\.skirnir\.executors\[0\]',
    ):
        _validate_runners(skirnir=_runner_config('a', executor))


def test_runner_tokens_must_differ() -> None:
    with pytest.raises(InvalidRunnerConfigError, match='duplicates'):
        _validate_runners(
            skirnir=_runner_config('a', 'one'),
            laptop=_runner_config('a', 'two'),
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
async def test_schedules_dispatch_runner_jobs_native_turns_and_skip_missed(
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
        runner = ScheduledTurnRunner(
            _config,
            lambda: fake_turns,
            lambda: notes,
        )
        service = ScheduleService(
            database,
            application.resolve(GUIDContract),
            clock,
            _config(),
            turns=lambda: runner,
            logger=application.resolve(Logger),
        )
        jobs = application.resolve(JobServiceContract)
        turn_scope = TurnScope(
            actor='telegram:primary:7',
            agent='scout',
            channel='primary',
            chat='77',
            account='acc-7',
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

        # Runner job schedule accepts native RFC 5545 rrule directly and preserves origin_scope
        runner_tool = SchedulesTool(
            service,
            SchedulesToolConfig(kind='schedules', executors=(_EXECUTORS[0],)),
            turn_scope,
        )
        job_raw = await runner_tool.invoke(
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
        assert isinstance(job_raw, str)
        created_job = Schedule.model_validate_json(job_raw)
        assert created_job.rrule == 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0'
        assert created_job.executor == _EXECUTORS[0]
        assert created_job.origin_scope == created_native.origin_scope

        # On-time dispatch at 09:00 Asia/Taipei (01:00 UTC)
        clock.current = datetime(2026, 12, 9, 1, 0, 10, tzinfo=UTC)
        await service.dispatch()
        await asyncio.sleep(0)

        assert len(fake_turns.requests) == 1
        req = fake_turns.requests[0]
        assert (req.channel, req.chat, req.policy.agent) == ('primary', '77', 'scout')
        assert req.prompts[0].text == 'Morning briefing'
        assert req.prompts[0].memory_scope == 'han-vault'
        assert notes.sent == [('primary', '77', 'Morning briefing ready.')]

        queued = await jobs.list(ADMIN, kind='scheduled-dream')
        assert len(queued.runs) == 1
        assert queued.runs[0].origin_scope == created_job.origin_scope
        assert queued.runs[0].notify == 'finish'

        # Missed run (2 hours late after next day's 09:00) is skipped, never re-run
        clock.current = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
        await service.dispatch()
        assert len(fake_turns.requests) == 1
        assert len((await jobs.list(ADMIN, kind='scheduled-dream')).runs) == 1

        remaining = await service.for_conversation(
            JobScope(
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
                    JobScope(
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
async def test_a_job_borrows_the_agents_own_chat_tools(database_url: str) -> None:
    executor = _EXECUTORS[36]
    async with _harness(database_url, Memory()) as h:
        scope = TurnScope(
            actor='identity:1',
            agent='crew',
            channel='doraemon',
            chat='42',
            handle='hanhan',
            memory_scope='hanhan',
        )
        agent = _config().section(AGENTS).root['crew']
        local = dict((await h.configured.collect(agent, scope)).tools)
        config = JobsToolConfig(kind='runs', executors=(executor,))
        tool = build_jobs(h.jobs, config, scope)
        await tool.run(JobsParams(action='create', kind='research', prompt='look'))
        token = (await h.claim(executor)).json()['token']

        listed = await _rpc(h.client, token, 'tools/list', {})
        names = [item['name'] for item in listed['tools']]
        # NOTE: fetch stays local: a runner has its own network and shell
        assert set(names) == {
            'notify_user',
            'schedules',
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
        assert h.notes.sent[-1] == ('doraemon', '42', 'halfway there')
