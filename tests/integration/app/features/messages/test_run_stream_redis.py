from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts.runs import RunFrame, RunStreamSnapshot
from app.features.messages.runs import RunStream, stream_id
from app.features.messages.store import RedisReplayStore
from app.features.runs.entities import Run
from app.features.runs.exceptions import StreamExpiredError
from app.features.runs.streams import RunEvents
from lib.redis import RedisManager
from tests.helpers.logging import make_logger

pytestmark = pytest.mark.integration


async def test_stream_epoch_survives_lease_loss_and_changes_after_eviction(
    redis_url: str,
) -> None:
    redis = RedisManager({None: redis_url})
    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=60,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='web',
    )
    index = 'test:run-stream:' + uuid4().hex
    store = RedisReplayStore(
        redis,
        lease=timedelta(seconds=60),
        index=index,
        capacity=1,
    )
    stream = RunStream(store, make_logger())
    reader = RunEvents(stream)
    identifier = stream_id(str(run.id))
    try:
        assert (
            await stream.append(
                str(run.id),
                'web',
                [RunFrame(event='delta', data={'text': 'one'})],
            )
            == 1
        )
        first = await reader.page(run, None, 20)
        cursor = first.data[0].seq
        async with redis.connect() as client:
            await client.delete(f'huginn:turn:{identifier}:lease')
        assert (
            await stream.append(
                str(run.id),
                'web',
                [RunFrame(event='delta', data={'text': 'two'})],
            )
            == 1
        )
        second = await reader.page(run, cursor, 20)
        assert second.data[0].seq == cursor.split(':')[0] + ':2'
        async with redis.connect() as client:
            await client.delete(
                f'huginn:turn:{identifier}:meta',
                f'huginn:turn:{identifier}:events',
                f'huginn:turn:{identifier}:lease',
            )
        assert (
            await stream.append(
                str(run.id),
                'web',
                [RunFrame(event='delta', data={'text': 'new'})],
            )
            == 1
        )
        with pytest.raises(StreamExpiredError):
            await reader.page(run, cursor, 20)
        restarted = await reader.page(run, None, 20)
        assert restarted.data[0].seq.split(':')[0] != cursor.split(':')[0]
        async with redis.connect() as client:
            await client.delete(f'huginn:turn:{identifier}:meta')
        with pytest.raises(StreamExpiredError):
            await reader.page(run.model_copy(update={'status': 'succeeded'}), None, 20)
    finally:
        async with redis.connect() as client:
            await client.delete(
                index,
                f'huginn:turn:{identifier}:meta',
                f'huginn:turn:{identifier}:events',
                f'huginn:turn:{identifier}:lease',
            )
        await redis.dispose()


async def test_another_http_instance_follows_an_accepted_event_run(
    redis_url: str,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from app.contracts.channels import ChannelReplyContract
    from app.features.agents.entities import TurnRequest
    from app.features.messages.events import EventHTTP
    from tests.helpers.event_execution import execution, run_client
    from tests.helpers.http_api import StreamingTurns, events

    producer_redis = RedisManager({None: redis_url})
    reader_redis = RedisManager({None: redis_url})
    index = 'test:run-stream:' + uuid4().hex
    producer_stream = RunStream(
        RedisReplayStore(producer_redis, index=index),
        make_logger(),
    )
    reader_stream = RunStream(
        RedisReplayStore(reader_redis, index=index),
        make_logger(),
    )
    first, proceed, observed = (asyncio.Event() for _ in range(3))
    turns = StreamingTurns()

    async def handle(request: TurnRequest, reply: ChannelReplyContract) -> None:
        await reply.on_text('first')
        first.set()
        await proceed.wait()
        await reply.on_text('second')
        await reply.finish()

    turns.handle = AsyncMock(side_effect=handle)
    reader = object.__new__(EventHTTP)
    reader.stream = reader_stream
    read = reader_stream.read

    async def observe(
        stream: str,
        owner: str,
        after: int,
        limit: int,
    ) -> RunStreamSnapshot | None:
        snapshot = await read(stream, owner, after, limit)
        if snapshot is not None and snapshot.frames:
            observed.set()
        return snapshot

    reader_stream.read = AsyncMock(side_effect=observe)
    keys = [index]
    requests = []
    try:
        async with (
            execution(turns, stream_override=producer_stream) as (_, task, run),
            asyncio.timeout(5),
        ):
            identifier = stream_id(str(run.id))
            keys.extend(
                f'huginn:turn:{identifier}:{part}'
                for part in ('meta', 'events', 'lease')
            )
            await first.wait()
            async with run_client(reader, run) as (_, client):
                path = f'/v1/runs/{run.id}/events'
                page = await client.get(path)
                assert page.status_code == 200
                cursor = page.json()['data'][0]['seq']
                assert await reader_stream.read(str(run.id), 'foreign', 0, 20) is None
                observed.clear()
                following = asyncio.create_task(
                    client.get(path, headers={'Accept': 'text/event-stream'}),
                )
                requests.append(following)
                await observed.wait()
                assert not task.done()
                assert not following.done()
                proceed.set()
                await task
                response = await following
                assert [name for name, _ in events(response.text)] == [
                    'delta',
                    'delta',
                    'done',
                ]
                resumed = await client.get(path, headers={'Last-Event-ID': cursor})
                assert [frame['event'] for frame in resumed.json()['data']] == [
                    'delta',
                    'done',
                ]
                assert resumed.json()['data'][0]['data'] == {'text': 'second'}
                turns.handle.assert_awaited_once()
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
        async with producer_redis.connect() as client:
            await client.delete(*keys)
        await reader_redis.dispose()
        await producer_redis.dispose()


async def test_run_stream_capacity_is_reclaimed_after_terminal_retention(
    redis_url: str,
) -> None:
    import asyncio

    redis = RedisManager({None: redis_url})
    index = 'test:run-stream:' + uuid4().hex
    store = RedisReplayStore(
        redis,
        index=index,
        capacity=1,
        retention=timedelta(seconds=1),
    )
    stream = RunStream(store, make_logger())
    first, second = str(uuid4()), str(uuid4())
    keys = [index]
    for run in (first, second):
        keys.extend(
            f'huginn:turn:{stream_id(run)}:{part}'
            for part in ('meta', 'events', 'lease')
        )
    try:
        assert (
            await stream.append(first, 'web', [RunFrame(event='done', data={})], 'done')
            == 1
        )
        original = await stream.read(first, 'web', 0, 20)
        assert original is not None
        assert original.state == 'done'
        assert not original.alive
        async with redis.connect() as client:
            for part in ('meta', 'events'):
                ttl = await client.pttl(f'huginn:turn:{stream_id(first)}:{part}')
                assert 0 < ttl <= 1000
        assert (
            await stream.append(
                second,
                'web',
                [RunFrame(event='delta', data={'text': 'waiting'})],
            )
            == 0
        )
        await asyncio.sleep(1.1)
        assert await stream.read(first, 'web', 0, 20) is None
        assert (
            await stream.append(
                second,
                'web',
                [RunFrame(event='done', data={})],
                'done',
            )
            == 1
        )
    finally:
        async with redis.connect() as client:
            await client.delete(*keys)
        await redis.dispose()
