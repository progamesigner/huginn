from dataclasses import replace
from typing import override
from unittest.mock import MagicMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import update

from app.contracts.channels import ChannelNotifierContract
from app.core.config.registry import HuginnConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.jobs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.jobs.contracts import JobServiceContract
from app.features.jobs.sources.sqlalchemy import JobRecord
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
_EXECUTOR = 'workstation/codex/main'
_MCP = {'accept': 'application/json, text/event-stream'}


class Notes(ChannelNotifierContract):
    sent: list[tuple[str, str, str]]

    def __init__(self) -> None:
        self.sent = []

    @override
    async def notify(self, channel: str, chat: str, text: str) -> None:
        self.sent.append((channel, chat, text))


def _config() -> HuginnConfig:
    config = make_config(api_key(agent='scout'))
    runner = RunnerConfig(token=SecretStr('runner-key'), executors=(_EXECUTOR,))
    return replace(
        config,
        sections={
            **config.sections,
            RUNNERS.key: RunnerConfigList({'workstation': runner}),
        },
    )


async def _lapse(database: DatabaseManager, job: str) -> None:
    async with database.transaction() as session:
        await session.execute(
            update(JobRecord)
            .where(JobRecord.id == UUID(job))
            .values(lease_until=JobRecord.created_at),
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
async def test_a_job_is_claimed_reported_reclaimed_after_its_lease_and_fenced(
    database_url: str,
) -> None:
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
        jobs = application.resolve(JobServiceContract)
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app),
                base_url='http://huginn',
            ) as client,
        ):
            # NOTE: other tests share the database, so drain what is already queued
            while (
                await client.post(
                    '/v1/jobs/claim',
                    headers=_RUNNER,
                    json={'executors': [_EXECUTOR]},
                )
            ).status_code == 200:
                pass
            job = await jobs.create(
                'test',
                ['otter/claude/work', _EXECUTOR],
                {'prompt': 'say hi'},
                timeout_s=60,
                max_attempts=2,
                origin=('doraemon', '42'),
            )

            stranger = await client.post(
                '/v1/jobs/claim',
                headers={'Authorization': 'Bearer nope'},
                json={'executors': [_EXECUTOR]},
            )
            foreign = await client.post(
                '/v1/jobs/claim',
                headers=_RUNNER,
                json={'executors': ['otter/claude/work']},
            )
            first = await client.post(
                '/v1/jobs/claim',
                headers=_RUNNER,
                json={'executors': [_EXECUTOR]},
            )
            empty = await client.post(
                '/v1/jobs/claim',
                headers=_RUNNER,
                json={'executors': [_EXECUTOR]},
            )
            assert (stranger.status_code, foreign.status_code) == (401, 403)
            assert first.status_code == 200
            assert empty.status_code == 204
            claimed = first.json()
            assert claimed['job']['id'] == str(job.id)
            assert (claimed['executor'], claimed['job']['attempt']) == (_EXECUTOR, 1)
            stale = claimed['token']

            beat = await client.post(
                f'/v1/jobs/{job.id}/heartbeat',
                headers=_RUNNER,
                json={'token': stale},
            )
            assert beat.json() == {'status': 'running', 'cancelled': False}

            headers, call = _notify(stale, 'hello from the job')
            told = await client.post('/v1/worker/mcp', headers=headers, json=call)
            refused = await client.post(
                '/v1/worker/mcp',
                headers=_notify('forged', 'x')[0],
                json=call,
            )
            assert told.status_code == 200
            assert told.json()['result']['isError'] is False
            assert notes.sent == [('doraemon', '42', 'hello from the job')]
            assert refused.status_code == 401

            await _lapse(database, str(job.id))
            second = await client.post(
                '/v1/jobs/claim',
                headers=_RUNNER,
                json={'executors': [_EXECUTOR]},
            )
            assert second.json()['job']['attempt'] == 2
            fresh = second.json()['token']

            late = await client.post(
                f'/v1/jobs/{job.id}/finish',
                headers=_RUNNER,
                json={'token': stale, 'succeeded': False, 'error': 'late'},
            )
            done = await client.post(
                f'/v1/jobs/{job.id}/finish',
                headers=_RUNNER,
                json={'token': fresh, 'succeeded': True, 'result': {'ok': 1}},
            )
            assert late.status_code == 404
            assert done.json() == {'status': 'succeeded'}

            await _lapse(database, str(job.id))
            assert (
                await client.post(
                    '/v1/jobs/claim',
                    headers=_RUNNER,
                    json={'executors': [_EXECUTOR]},
                )
            ).status_code == 204

            last = await jobs.create(
                'test',
                [_EXECUTOR],
                {},
                timeout_s=60,
                max_attempts=1,
            )
            once = await client.post(
                '/v1/jobs/claim',
                headers=_RUNNER,
                json={'executors': [_EXECUTOR]},
            )
            assert once.json()['job']['id'] == str(last.id)
            await _lapse(database, str(last.id))
            assert (
                await client.post(
                    '/v1/jobs/claim',
                    headers=_RUNNER,
                    json={'executors': [_EXECUTOR]},
                )
            ).status_code == 204
            expired = next(item for item in await jobs.recent() if item.id == last.id)
            assert (expired.status, expired.error) == (
                'failed',
                'lease expired with no attempts left',
            )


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
            [_EXECUTOR],
            {},
            timeout_s=60,
            idempotency_key='dream:workstation:test-key',
        )
        again = await jobs.create(
            'dream',
            [_EXECUTOR],
            {'changed': True},
            timeout_s=60,
            idempotency_key='dream:workstation:test-key',
        )

    assert again.id == first.id
    assert again.payload == {}
