import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message

from app.core import streaming
from app.core.exceptions import InvalidRequestError
from lib.router import Request


async def test_stream_errors_are_safe_problems_without_resume_ids() -> None:
    async def source() -> AsyncGenerator[str]:
        yield 'id: 1\nevent: message\ndata: {}\n\n'
        raise InvalidRequestError('Bad cursor')

    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/events',
            'headers': [],
            'query_string': b'token=secret',
        },
    )
    frames = [
        frame
        async for frame in streaming.problem_stream(source(), request, MagicMock())
    ]
    assert frames[1].startswith('event: problem\n')
    assert '"status":400' in frames[1]
    assert 'id:' not in frames[1]
    assert 'secret' not in frames[1]


async def test_slow_reader_timeout_closes_the_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streaming, '_SEND_TIMEOUT', 0.01)
    closed = []

    async def source() -> AsyncGenerator[str]:
        try:
            yield 'data: {}\n\n'
        finally:
            closed.append(True)

    async def send(message: Message) -> None:
        if message['type'] == 'http.response.body':
            await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        await streaming.EventResponse(source()).stream_response(send)
    assert closed == [True]


@pytest.mark.parametrize(
    ('header', 'accepted'),
    [
        ('TEXT/EVENT-STREAM', True),
        ('text/event-stream;q=0', False),
        ('application/json, text/event-stream; q=0.8', True),
        ('text/event-stream;q=invalid', False),
        ('text/event-streaming', False),
    ],
)
def test_event_accept_negotiation(header: str, accepted: bool) -> None:
    assert streaming.accepts_events(header) is accepted


async def test_stream_expiry_keeps_canonical_resource_link_in_problem() -> None:
    import json
    from uuid import uuid4

    from app.features.runs.exceptions import StreamExpiredError

    run = uuid4()

    async def source() -> AsyncGenerator[str]:
        yield ': ping\n\n'
        raise StreamExpiredError('Run stream expired', run=run)

    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/events',
            'headers': [],
            'query_string': b'',
        },
    )
    frames = [
        frame
        async for frame in streaming.problem_stream(source(), request, MagicMock())
    ]
    body = json.loads(frames[1].split('data: ', 1)[1])
    assert body['status'] == 410
    assert body['links'] == {'run': f'/v1/runs/{run}'}


async def test_signals_follow_savepoints_and_session_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(streaming.SIGNALS, 'notify', seen.append)
    async with AsyncSession() as session:
        async with session.begin():
            streaming.schedule_signal(session, 'outer')
            nested = await session.begin_nested()
            streaming.schedule_signal(session, 'discard')
            async with session.begin_nested():
                streaming.schedule_signal(session, 'discard too')
            await nested.rollback()
            async with session.begin_nested():
                streaming.schedule_signal(session, 'keep')
            streaming.schedule_signal(session, 'keep')
            assert not seen
        assert sorted(seen) == ['keep', 'outer']
        seen.clear()
        async with session.begin_nested():
            streaming.schedule_signal(session, 'rollback')
        await session.rollback()
        await session.begin()
        streaming.schedule_signal(session, 'closed')
        await session.close()
        async with session.begin():
            streaming.schedule_signal(session, 'next')
        assert seen == ['next']
