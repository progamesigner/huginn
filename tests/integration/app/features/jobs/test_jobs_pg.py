import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import override
from unittest.mock import MagicMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import func, update

from app.contracts.channels import ChannelNotifierContract
from app.core.config.registry import HuginnConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.jobs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.jobs.contracts import JobServiceContract
from app.features.jobs.exceptions import JobConflictError
from app.features.jobs.sources.sqlalchemy import AttemptRecord
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.mcp import MCPClientContract
from lib.redis import RedisContract
from lib.router import RouterContract
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.messages.test_native_chat import api_key, make_config

pytestmark = pytest.mark.integration

_RUNNER = {'Authorization': 'Bearer runner-key'}
# NOTE: each test claims for its own executor, so jobs other tests leave behind never match
_EXECUTORS = tuple(f'workstation/codex/t{index}' for index in range(8))
_MCP = {'accept': 'application/json, text/event-stream'}


class Notes(ChannelNotifierContract):
    sent: list[tuple[str, str, str]]

    def __init__(self) -> None:
        self.sent = []

    @override
    async def notify(self, channel: str, chat: str, text: str) -> None:
        self.sent.append((channel, chat, text))


@dataclass
class Harness:
    jobs: JobServiceContract
    client: httpx2.AsyncClient
    database: DatabaseManager
    notes: Notes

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

    async def report(
        self,
        attempt: str,
        token: str,
        **body: object,
    ) -> httpx2.Response:
        return await self.client.put(
            f'/v1/attempts/{attempt}/outcome',
            headers={'Authorization': f'Bearer {token}'},
            json=body,
        )

    async def job(self, id: UUID) -> tuple[str, str | None, bool]:
        job = next(item for item in await self.jobs.recent(200) if item.id == id)
        return job.status, job.error, job.finished_at is not None

    async def overdue(self, job: UUID, **values: object) -> None:
        """Push a job's running attempt past its lease or deadline, then sweep."""
        async with self.database.transaction() as session:
            await session.execute(
                update(AttemptRecord)
                .where(AttemptRecord.job_id == job, AttemptRecord.status == 'running')
                .values(**values),
            )
        await self.jobs.sweep()


def _config() -> HuginnConfig:
    config = make_config(api_key(agent='scout'))
    runner = RunnerConfig(token=SecretStr('runner-key'), executors=_EXECUTORS)
    return replace(
        config,
        sections={
            **config.sections,
            RUNNERS.key: RunnerConfigList({'workstation': runner}),
        },
    )


@asynccontextmanager
async def _harness(database_url: str) -> AsyncGenerator[Harness]:
    database = DatabaseManager({None: database_url})
    notes = Notes()
    application = build()
    with (
        application.use(DatabaseContract, database),
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, _config()),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(ChannelNotifierContract, notes),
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
            )


def _notify(token: str, text: str) -> tuple[dict[str, str], dict[str, object]]:
    call = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 'notify_user', 'arguments': {'text': text}},
    }
    return {**_MCP, 'Authorization': f'Bearer {token}'}, call


@pytest.mark.usefixtures('_migrated')
async def test_an_attempt_is_claimed_renewed_lost_and_fenced(database_url: str) -> None:
    executor = _EXECUTORS[0]
    async with _harness(database_url) as h:
        job = await h.jobs.create(
            'test',
            ['otter/claude/work', executor],
            {'prompt': 'say hi'},
            timeout_s=60,
            max_attempts=2,
            origin=('doraemon', '42'),
        )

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
        assert claimed['job']['id'] == str(job.id)
        assert (claimed['attempt']['executor'], claimed['attempt']['number']) == (
            executor,
            1,
        )

        beat = await h.renew(stale, stale_token)
        assert beat.status_code == 200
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

        done = await h.report(fresh, fresh_token, status='succeeded', result={'ok': 1})
        again = await h.report(fresh, fresh_token, status='succeeded', result={'ok': 1})
        flipped = await h.report(fresh, fresh_token, status='failed')
        assert done.json() == {'attempt': 'succeeded', 'job': 'succeeded'}
        assert again.json() == done.json()
        assert flipped.status_code == 409
        assert (await h.claim(executor)).status_code == 204


@pytest.mark.usefixtures('_migrated')
async def test_every_way_a_job_fails_for_good_tells_its_chat(database_url: str) -> None:
    executor = _EXECUTORS[1]
    async with _harness(database_url) as h:
        origin = ('doraemon', '7')
        lost = await h.jobs.create(
            'lost',
            [executor],
            {},
            timeout_s=60,
            max_attempts=1,
            origin=origin,
        )
        await h.claim(executor)
        await h.overdue(lost.id, lease_until=func.now() - timedelta(seconds=1))

        slow = await h.jobs.create(
            'slow',
            [executor],
            {},
            timeout_s=60,
            max_attempts=2,
            origin=origin,
        )
        await h.claim(executor)
        await h.overdue(slow.id, deadline=func.now() - timedelta(seconds=1))

        broken = await h.jobs.create(
            'broken',
            [executor],
            {},
            timeout_s=60,
            max_attempts=2,
            origin=origin,
        )
        claimed = (await h.claim(executor)).json()
        await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='no PROMPT.md',
        )

        stale = await h.jobs.create(
            'stale',
            [executor],
            {},
            timeout_s=60,
            expires_after=timedelta(seconds=-1),
            origin=origin,
        )
        await h.jobs.sweep()

        assert await h.job(lost.id) == (
            'failed',
            'lease expired with no attempts left',
            True,
        )
        assert await h.job(slow.id) == (
            'failed',
            'attempt 1 ran past its 60s timeout',
            True,
        )
        assert await h.job(broken.id) == ('failed', 'no PROMPT.md', True)
        assert await h.job(stale.id) == (
            'failed',
            'no runner claimed it before it expired',
            True,
        )
        assert [text.split(':')[0] for *_, text in h.notes.sent] == [
            f'Job lost ({lost.id}) failed',
            f'Job slow ({slow.id}) failed',
            f'Job broken ({broken.id}) failed',
            f'Job stale ({stale.id}) failed',
        ]


@pytest.mark.usefixtures('_migrated')
async def test_a_renewal_never_reaches_past_the_deadline(database_url: str) -> None:
    executor = _EXECUTORS[2]
    async with _harness(database_url) as h:
        await h.jobs.create('short', [executor], {}, timeout_s=5)
        claimed = (await h.claim(executor)).json()
        lease = (await h.renew(claimed['attempt']['id'], claimed['token'])).json()

        assert lease['lease_until'] == claimed['attempt']['deadline']


@pytest.mark.usefixtures('_migrated')
async def test_a_retryable_failure_queues_the_job_again(database_url: str) -> None:
    executor = _EXECUTORS[3]
    async with _harness(database_url) as h:
        job = await h.jobs.create('quota', [executor], {}, timeout_s=60, max_attempts=2)
        first = (await h.claim(executor)).json()
        retried = await h.report(
            first['attempt']['id'],
            first['token'],
            status='failed',
            error='quota spent',
            retry_after=0,
        )
        assert retried.json() == {'attempt': 'failed', 'job': 'queued'}

        second = (await h.claim(executor)).json()
        final = await h.report(
            second['attempt']['id'],
            second['token'],
            status='failed',
            error='quota spent',
            retry_after=0,
        )
        # NOTE: no attempts left, so a retry request is a final failure
        assert final.json() == {'attempt': 'failed', 'job': 'failed'}
        assert await h.job(job.id) == ('failed', 'quota spent', True)


@pytest.mark.usefixtures('_migrated')
async def test_a_cancelled_job_finishes_when_its_attempt_ends(
    database_url: str,
) -> None:
    executor = _EXECUTORS[4]
    async with _harness(database_url) as h:
        queued = await h.jobs.create('queued', [executor], {}, timeout_s=60)
        await h.jobs.cancel(queued.id)
        assert await h.job(queued.id) == ('cancelled', None, True)

        reported = await h.jobs.create('reported', [executor], {}, timeout_s=60)
        claimed = (await h.claim(executor)).json()
        await h.jobs.cancel(reported.id)
        assert await h.job(reported.id) == ('cancelled', None, False)
        lease = await h.renew(claimed['attempt']['id'], claimed['token'])
        assert lease.json()['cancelled'] is True
        done = await h.report(
            claimed['attempt']['id'],
            claimed['token'],
            status='failed',
            error='stopped',
        )
        assert done.json() == {'attempt': 'failed', 'job': 'cancelled'}
        assert await h.job(reported.id) == ('cancelled', None, True)

        abandoned = await h.jobs.create('abandoned', [executor], {}, timeout_s=60)
        await h.claim(executor)
        await h.jobs.cancel(abandoned.id)
        await h.overdue(abandoned.id, lease_until=func.now() - timedelta(seconds=1))
        assert await h.job(abandoned.id) == ('cancelled', None, True)
        assert h.notes.sent == []


@pytest.mark.usefixtures('_migrated')
async def test_a_waiting_claim_wakes_on_notify(database_url: str) -> None:
    executor = _EXECUTORS[5]
    async with _harness(database_url) as h:
        # NOTE: give the supervisor's LISTEN connection time to open
        await asyncio.sleep(0.5)
        loop = asyncio.get_running_loop()
        started = loop.time()
        waiting = asyncio.create_task(h.claim(executor, wait=20))
        await asyncio.sleep(0.5)
        job = await h.jobs.create('wake', [executor], {}, timeout_s=60)
        claimed = await waiting

        assert claimed.json()['job']['id'] == str(job.id)
        # NOTE: well under the 5s poll, so the NOTIFY woke it
        assert loop.time() - started < 3


@pytest.mark.usefixtures('_migrated')
async def test_an_idempotency_key_names_one_job(database_url: str) -> None:
    application = build()
    with (
        application.use(DatabaseContract, DatabaseManager({None: database_url})),
        application.use(HuginnConfig, _config()),
    ):
        jobs = application.resolve(JobServiceContract)
        first = await jobs.create(
            'dream',
            [_EXECUTORS[6]],
            {},
            timeout_s=60,
            idempotency_key='dream:workstation:test-key',
        )
        again = await jobs.create(
            'dream',
            [_EXECUTORS[6]],
            {},
            timeout_s=60,
            idempotency_key='dream:workstation:test-key',
        )
        with pytest.raises(JobConflictError):
            await jobs.create(
                'dream',
                [_EXECUTORS[6]],
                {'changed': True},
                timeout_s=60,
                idempotency_key='dream:workstation:test-key',
            )

    assert again.id == first.id
