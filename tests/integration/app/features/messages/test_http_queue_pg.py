import asyncio
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.messages.event_schemas import CreateEvent, EventTarget
from app.features.messages.exceptions import ConversationBusyError
from app.features.messages.runs import RunStream, stream_id
from app.features.messages.store import RedisReplayStore
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.redis import RedisManager
from tests.helpers.logging import make_logger

from .test_event_http_pg import http_service, principal

pytestmark = pytest.mark.integration


async def test_routing_failure_cannot_prevent_http_acceptance(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    assert isinstance(service.turns, MagicMock)
    service.turns.plan.side_effect = RuntimeError('router unavailable')
    body = CreateEvent(
        text='queue this',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    receipt, replayed = await service.create(body, principal(), 'route')
    assert not replayed
    assert receipt.run is not None
    run = await session.get(AgentRunRecord, receipt.run.id)
    assert run is not None
    assert run.agent == 'scout'
    assert run.status == 'queued'
    service.turns.plan.assert_not_awaited()
    service.turns.handle.assert_not_awaited()


async def test_worker_can_claim_once_after_http_shutdown_and_receipt_replay(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal('alice')
    body = CreateEvent(
        text='answer once',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    receipt, _ = await service.create(body, caller, 'disconnect')
    del service
    assert receipt.run is not None

    reopened = http_service(session)
    replay, repeated = await reopened.create(body, caller, 'disconnect')
    assert repeated
    assert replay.run == receipt.run
    assert replay.event.id == receipt.event.id
    queue = TurnRepository(session, reopened.guid)
    now = reopened.clock.now()
    turn = await queue.claim(now, topic=True, sources=('http:',))
    assert turn is not None
    assert turn.claim.run == receipt.run.id
    assert not turn.abandoned
    assert await queue.claim(now, topic=True, sources=('http:',)) is None
    inputs = await session.scalars(
        select(EventRecord.id).where(EventRecord.agent_run_id == turn.claim.run),
    )
    assert list(inputs) == [receipt.event.id]


async def test_queued_http_reply_keeps_topic_busy_across_request_processes(
    session: AsyncSession,
) -> None:
    first, second = http_service(session), http_service(session)
    caller = principal()
    body = CreateEvent(
        text='first',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    accepted, _ = await first.create(body, caller, 'one')
    assert accepted.run is not None
    with pytest.raises(ConversationBusyError):
        await second.create(
            body.model_copy(update={'text': 'second'}),
            caller,
            'two',
        )
    replay, repeated = await second.create(body, caller, 'one')
    assert repeated
    assert replay.run == accepted.run


async def test_http_shutdown_leaves_the_accepted_stream_open_for_the_worker(
    session: AsyncSession,
    redis_url: str,
) -> None:
    service = http_service(session)
    caller = principal()
    redis = RedisManager({None: redis_url})
    index = 'test:run-stream:' + uuid4().hex
    keys = [index]
    stream = RunStream(RedisReplayStore(redis, index=index), make_logger())
    service.stream = stream
    assert isinstance(service.turns, MagicMock)
    pending = asyncio.Event()

    async def wait_for_answer(*args: object) -> None:
        await pending.wait()

    service.turns.handle.side_effect = wait_for_answer
    body = CreateEvent(
        text='still waiting',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    try:
        receipt, _ = await service.create(body, caller, 'stream')
        assert receipt.run is not None
        run = str(receipt.run.id)
        keys.extend(
            f'huginn:turn:{stream_id(run)}:{part}'
            for part in ('meta', 'events', 'lease')
        )
        owner = caller.client.key
        await stream.keep(run, owner)
        del service
        snapshot = await stream.read(run, owner, 0, 20)
        assert snapshot is not None
        assert snapshot.state == 'running'
        assert snapshot.count == 0
    finally:
        async with redis.connect() as client:
            await client.delete(*keys)
        await redis.dispose()


@pytest.mark.parametrize('outcome', ['takeover', 'failed', 'cancelled', 'timeout'])
async def test_worker_settlement_survives_a_lost_stream_acknowledgement(
    session: AsyncSession,
    redis_url: str,
    outcome: str,
) -> None:
    from unittest.mock import AsyncMock

    from app.contracts.runs import TurnSource
    from app.core.exceptions import RunCancelledError
    from app.features.messages.http_turns import HTTPOutcomes, WorkerReply
    from app.features.runs.background import TurnWorker
    from app.features.runs.entities import ADMIN
    from app.features.runs.repositories import RunRepository
    from app.features.runs.services import Signals
    from tests.helpers.http_api import StreamingTurns

    service, caller = http_service(session), principal()
    redis = RedisManager({None: redis_url})
    index = 'test:run-stream:' + uuid4().hex
    stream = RunStream(RedisReplayStore(redis, index=index), make_logger())
    service.stream = stream
    owner = caller.client.key
    service.turns = StreamingTurns(
        'fresh',
        ending='timeout' if outcome == 'timeout' else 'complete',
    )
    worker = TurnWorker(
        [TurnSource('http:', lambda: True, service.answer)],
        lambda: service.database,
        MagicMock(),
        lambda: None,
        Signals(),
        service.guid,
        service.clock,
        make_logger(),
    )
    keys = [index]
    try:
        body = CreateEvent(
            text='one input',
            respond=True,
            target=EventTarget(channel='http', chat=uuid4().hex),
        )
        receipt, _ = await service.create(body, caller, 'worker')
        assert receipt.run is not None
        run = receipt.run.id
        keys.extend(
            f'huginn:turn:{stream_id(str(run))}:{part}'
            for part in ('meta', 'events', 'lease')
        )
        stale = None
        expected = ['cancelled']
        if outcome == 'cancelled':
            await RunRepository(session, service.guid).cancel(
                ADMIN,
                run,
                service.clock.now(),
            )
            assert not await worker.process(topic=True)
        else:
            if outcome == 'takeover':
                queue = TurnRepository(session, service.guid)
                original = await queue.claim(
                    service.clock.now(),
                    topic=True,
                    sources=('http:',),
                )
                assert original is not None
                stale = WorkerReply(
                    stream,
                    original.claim,
                    owner,
                    service.database,
                    blobs=service.blobs,
                    grant_owner=owner,
                )
                await stale.on_text('partial')
                await queue.hand_over(original, service.clock.now())
                assert not await HTTPOutcomes(
                    lambda: service.database,
                    lambda: stream,
                    make_logger(),
                ).drain(str(run), owner)
                expected = ['delta', 'retry', 'routed', 'delta', 'done']
            elif outcome == 'failed':
                service.turns.plan = AsyncMock(
                    side_effect=RuntimeError('router unavailable'),
                )
                expected = ['error']
            else:
                expected = ['routed', 'delta', 'error']
            assert await worker.process(topic=True)
            if stale is not None:
                with pytest.raises(RunCancelledError):
                    await stale.on_text('late')
        saved = await session.get(AgentRunRecord, run, populate_existing=True)
        assert saved is not None
        assert saved.finished_at is not None
        assert saved.status == {'takeover': 'succeeded', 'cancelled': 'cancelled'}.get(
            outcome,
            'failed',
        )
        assert not saved.payload
        assert isinstance(saved.output, dict)
        assert 'http_pending' in saved.output
        assert not await worker.process(topic=True)
        unavailable = MagicMock()
        unavailable.append = AsyncMock(return_value=0)
        assert not await HTTPOutcomes(
            lambda: service.database,
            lambda: unavailable,
            make_logger(),
        ).drain(str(run), owner)
        outcomes = HTTPOutcomes(lambda: service.database, lambda: stream, make_logger())
        transaction = await session.begin_nested()
        if outcome == 'cancelled':
            reader = RunStream(stream.store, make_logger(), outcomes.recover)
            assert await reader.read(str(run), 'other', 0, 20) is None
            snapshot = await reader.read(str(run), owner, 0, 20)
            assert snapshot is not None
            assert snapshot.state == 'cancelled'
        else:
            assert await outcomes.drain(str(run), owner)
        await transaction.rollback()
        assert await outcomes.drain(str(run), owner)
        assert not await outcomes.drain(str(run), owner)
        frames = await stream.recent(str(run), owner, 20)
        assert [frame.event for frame in frames] == expected
        assert await stream.read(str(run), 'foreign', 0, 20) is None
        assert (
            await session.scalar(
                select(EventRecord.id).where(EventRecord.agent_run_id == run),
            )
            == receipt.event.id
        )
    finally:
        async with redis.connect() as client:
            await client.delete(*keys)
        await redis.dispose()


async def test_committed_http_input_survives_a_lost_response_and_two_claimants(
    database_url: str,
) -> None:
    from app.features.runs.entities import RunScope
    from app.features.runs.repositories import RunRepository
    from lib.database import DatabaseManager
    from tests.architecture.test_migrations import _cloned_db

    async with (
        _cloned_db(database_url, 'head') as engine,
        AsyncSession(engine) as session,
    ):
        database = DatabaseManager(
            {None: engine.url.render_as_string(hide_password=False)},
        )
        caller = principal()
        body = CreateEvent(
            text='commit once',
            respond=True,
            target=EventTarget(channel='http', chat=uuid4().hex),
        )
        first, second = http_service(session), http_service(session)
        first.database = second.database = database
        try:
            answers = await asyncio.gather(
                first.create(body, caller, 'one'),
                second.create(
                    body.model_copy(update={'text': 'competing'}),
                    caller,
                    'two',
                ),
                return_exceptions=True,
            )
            assert (
                sum(isinstance(value, ConversationBusyError) for value in answers) == 1
            )
            winner = 0 if isinstance(answers[0], tuple) else 1
            accepted = answers[winner]
            assert isinstance(accepted, tuple)
            receipt, replayed = accepted
            assert not replayed
            assert receipt.run is not None
            again = http_service(session)
            again.database = database
            replay, repeated = await again.create(
                body if winner == 0 else body.model_copy(update={'text': 'competing'}),
                caller,
                ('one', 'two')[winner],
            )
            assert repeated
            assert replay == receipt
            scope = RunScope(
                creator='http:' + caller.client.key,
                channel=caller.client.key,
                executors=None,
            )
            detail = await RunRepository(session, again.guid).detail(
                scope,
                receipt.run.id,
            )
            assert detail is not None
            assert detail.run.status == 'queued'
            assert not detail.run.payload

            async def claim() -> UUID | None:
                async with database.transaction() as connection:
                    turn = await TurnRepository(connection, again.guid).claim(
                        again.clock.now(),
                        topic=True,
                        sources=('http:',),
                    )
                    return turn.claim.run if turn else None

            claimed = await asyncio.gather(claim(), claim())
            assert claimed.count(receipt.run.id) == 1
            assert claimed.count(None) == 1
        finally:
            await database.dispose()


async def test_full_index_does_not_block_ending_an_open_stream(
    database_url: str,
    redis_url: str,
) -> None:
    from app.core.exceptions import InternalServerError
    from app.features.messages.http_turns import HTTPOutcomes
    from app.features.runs.entities import ADMIN
    from app.features.runs.repositories import RunRepository
    from app.features.runs.streams import RunEvents
    from tests.architecture.test_migrations import _cloned_db

    async with (
        _cloned_db(database_url, 'head') as engine,
        AsyncSession(engine) as session,
    ):
        service, caller = http_service(session), principal()
        owner = caller.client.key
        redis = RedisManager({None: redis_url})
        index = 'test:run-stream:' + uuid4().hex
        store = RedisReplayStore(redis, index=index, capacity=1)
        stream = RunStream(store, make_logger())
        outcomes = HTTPOutcomes(lambda: service.database, lambda: stream, make_logger())
        keys = [index]
        runs = []
        try:
            for name in ('missing', 'open'):
                receipt, _ = await service.create(
                    CreateEvent(
                        text=name,
                        respond=True,
                        target=EventTarget(channel='http', chat=uuid4().hex),
                    ),
                    caller,
                    name,
                )
                assert receipt.run is not None
                run = receipt.run.id
                runs.append(str(run))
                keys.extend(
                    f'huginn:turn:{stream_id(str(run))}:{part}'
                    for part in ('meta', 'events', 'lease')
                )
                await RunRepository(session, service.guid).cancel(
                    ADMIN,
                    run,
                    service.clock.now(),
                )
            missing, opened = runs
            await stream.keep(missing, owner)
            async with redis.connect() as client:
                await client.delete(f'huginn:turn:{stream_id(missing)}:lease')
                await client.zrem(index, stream_id(missing))
            await stream.keep(opened, owner)
            reader = RunStream(store, make_logger(), outcomes.recover)
            assert await reader.read(missing, 'foreign', 0, 20) is None
            detail = await RunRepository(session, service.guid).detail(
                ADMIN,
                UUID(missing),
            )
            assert detail is not None
            events = RunEvents(reader)
            for _ in range(2):
                with pytest.raises(InternalServerError):
                    await events.snapshot(detail.run, None, 100)
            assert await outcomes.drain()
            frames = await stream.recent(opened, owner, 20)
            assert [frame.event for frame in frames] == ['cancelled']
            async with redis.connect() as client:
                await client.zrem(index, stream_id(opened))
            assert await outcomes.drain(missing, owner)
            replay = [frame async for frame in events.follow(detail.run, None)]
            assert len(replay) == 1
            assert 'event: cancelled' in replay[0]
        finally:
            async with redis.connect() as client:
                await client.delete(*keys)
            await redis.dispose()
