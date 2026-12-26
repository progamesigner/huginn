import asyncio
from unittest.mock import MagicMock
from uuid import uuid4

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
    try:
        receipt, replayed = await service.create(body, principal(), 'route')
        assert not replayed
        assert receipt.run is not None
        run = await session.get(AgentRunRecord, receipt.run.id)
        assert run is not None
        assert run.agent == 'scout'
        assert run.status == 'queued'
        service.turns.plan.assert_not_awaited()
        service.turns.handle.assert_not_awaited()
    finally:
        await service.dispose()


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
    await service.dispose()
    assert receipt.run is not None

    reopened = http_service(session)
    try:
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
    finally:
        await reopened.dispose()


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
    try:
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
    finally:
        await first.dispose()
        await second.dispose()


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
        await service.dispose()
        snapshot = await stream.read(run, owner, 0, 20)
        assert snapshot is not None
        assert snapshot.state == 'running'
        assert snapshot.count == 0
    finally:
        await service.dispose()
        async with redis.connect() as client:
            await client.delete(*keys)
        await redis.dispose()
