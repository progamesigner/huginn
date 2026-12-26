import pytest

from app.core.exceptions import InvalidRequestError
from app.features.messages.store import Snapshot
from app.features.runs.exceptions import StreamExpiredError
from app.features.runs.streams import run_page


def test_run_page_uses_epoch_cursor_and_tail_resume() -> None:
    snapshot = Snapshot(
        'running',
        True,
        2,
        (
            'id: 1\nevent: delta\ndata: {"text":"a"}\n\n',
            'id: 2\nevent: done\ndata: {}\n\n',
        ),
        epoch='abc',
    )
    result = run_page(snapshot, None, 20)
    assert [item.seq for item in result.data] == ['abc:1', 'abc:2']
    assert result.next_cursor is None
    assert run_page(snapshot, 'abc:2', 20).data == []
    with pytest.raises(StreamExpiredError):
        run_page(snapshot, 'old:1', 20)
    with pytest.raises(InvalidRequestError):
        run_page(snapshot, 'abc:99', 20)


async def test_run_reader_uses_authorized_origin_and_detects_restart() -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.messages.runs import RunStream, stream_id
    from app.features.runs.entities import Run
    from app.features.runs.streams import RunEvents
    from tests.helpers.logging import make_logger

    store = MagicMock()
    store.read = AsyncMock(return_value=Snapshot('running', True, 2, (), epoch='new'))
    stream = RunStream(store, make_logger())
    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='http:3:web:user:alice',
    )
    reader = RunEvents(stream)
    with pytest.raises(StreamExpiredError):
        await reader.page(run, 'old:1', 20)
    store.read.assert_awaited_once_with(
        stream_id(str(run.id)),
        run.origin_channel,
        1,
        21,
    )
    store.read.return_value = None
    with pytest.raises(StreamExpiredError):
        await reader.page(run.model_copy(update={'status': 'succeeded'}), None, 20)


async def test_follow_drains_terminal_frame_appended_between_reads() -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.runs.entities import Run
    from app.features.runs.streams import RunEvents

    empty = Snapshot('running', True, 0, (), epoch='abc')
    ended = Snapshot('done', False, 1, (), epoch='abc')
    final = Snapshot(
        'done',
        False,
        1,
        ('id: abc:1\nevent: done\ndata: {}\n\n',),
        epoch='abc',
    )
    stream = MagicMock()
    stream.read = AsyncMock(side_effect=[empty, ended, final, ended])
    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='web',
    )
    assert [frame async for frame in RunEvents(stream).follow(run, None)] == [
        'id: abc:1\nevent: done\ndata: {}\n\n',
    ]


async def test_run_http_json_sse_and_scope_errors_use_the_same_reader() -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    import httpx2
    from fastapi import FastAPI
    from starlette.exceptions import HTTPException

    from app.contracts.runs import RunStreamContract
    from app.core.dependencies import Provide
    from app.core.exceptions import AppError
    from app.core.renderers import render_app_error, render_http_error
    from app.features.messages.runs import RunStream
    from app.features.runs import endpoints
    from app.features.runs.contracts import RunServiceContract
    from app.features.runs.entities import Run, RunDetail, RunScope
    from app.features.runs.exceptions import RunNotFoundError
    from tests.helpers.logging import make_logger

    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='succeeded',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='http:3:web:user:alice',
    )
    scope = RunScope(creator='http:web', executors=None, channel='web')
    service = MagicMock()
    service.get = AsyncMock(return_value=RunDetail(run=run, attempts=()))
    store = MagicMock()
    store.read = AsyncMock(
        return_value=Snapshot(
            'done',
            False,
            1,
            ('id: abc:1\nevent: done\ndata: {}\n\n',),
            epoch='abc',
        ),
    )
    stream = RunStream(store, make_logger())
    app = FastAPI(
        exception_handlers={
            AppError: render_app_error,
            HTTPException: render_http_error,
        },
    )
    app.include_router(endpoints.router)
    app.dependency_overrides[endpoints._scope] = lambda: scope
    app.dependency_overrides[Provide(RunServiceContract)] = lambda: service
    app.state.container = MagicMock()
    app.state.container.resolve.side_effect = lambda binding: (
        stream if binding is RunStreamContract else make_logger()
    )
    path = f'/v1/runs/{run.id}/events'
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url='http://test',
    ) as client:
        response = await client.get(path)
        assert response.json() == {
            'data': [{'seq': 'abc:1', 'event': 'done', 'data': {}}],
            'next_cursor': None,
        }
        assert store.read.await_args is not None
        assert store.read.await_args.args[1] == run.origin_channel
        sse = await client.get(path, headers={'Accept': 'text/event-stream'})
        assert sse.status_code == 200
        assert sse.text == 'id: abc:1\nevent: done\ndata: {}\n\n'
        expired = await client.get(path, headers={'Last-Event-ID': 'old:1'})
        assert expired.status_code == 410
        assert expired.headers['Link'] == f'</v1/runs/{run.id}>; rel="canonical"'
        assert expired.json()['links'] == {'run': f'/v1/runs/{run.id}'}
        assert expired.headers['content-type'] == 'application/problem+json'
        for cursor, status in (('old:1', 410), ('abc:2', 400)):
            rejected = await client.get(
                path,
                headers={'Accept': 'text/event-stream', 'Last-Event-ID': cursor},
            )
            assert rejected.status_code == status
            assert rejected.headers['content-type'] == 'application/problem+json'
            if status == 410:
                assert rejected.json()['links'] == {'run': f'/v1/runs/{run.id}'}
        resumed = await client.get(path, params={'after': 'abc:1'})
        assert resumed.json()['data'] == []
        service.get.side_effect = RunNotFoundError('Run not found')
        store.read.reset_mock()
        denied = await client.get(path)
        assert denied.status_code == 404
        store.read.assert_not_awaited()


async def test_follow_rechecks_terminal_run_before_recreating_missing_stream() -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.runs.entities import Run
    from app.features.runs.streams import RunEvents

    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='web',
    )
    stream = MagicMock()
    stream.read = AsyncMock(return_value=None)
    stream.keep = AsyncMock()
    refresh = AsyncMock(return_value=run.model_copy(update={'status': 'succeeded'}))
    with pytest.raises(StreamExpiredError) as caught:
        await anext(RunEvents(stream).follow(run, None, refresh=refresh))
    assert caught.value.headers is not None
    assert caught.value.headers['Link'] == f'</v1/runs/{run.id}>; rel="canonical"'
    assert caught.value.links == {'run': f'/v1/runs/{run.id}'}
    stream.keep.assert_not_awaited()
    refresh.assert_awaited()


def test_pre_epoch_snapshot_expires_instead_of_emitting_invalid_cursor() -> None:
    with pytest.raises(StreamExpiredError):
        run_page(
            Snapshot('running', True, 1, ('id: 1\nevent: delta\ndata: {}\n\n',)),
            None,
            20,
        )


async def test_busy_stream_resets_heartbeat_and_reads_once_per_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.runs import streams
    from app.features.runs.entities import Run

    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='web',
    )
    stream = MagicMock()
    stream.read = AsyncMock(
        side_effect=[
            Snapshot(
                'done' if seq == 35 else 'running',
                seq < 35,
                seq,
                (f'id: abc:{seq}\nevent: delta\ndata: {{}}\n\n',),
                epoch='abc',
            )
            for seq in range(1, 36)
        ],
    )
    monkeypatch.setattr(streams.asyncio, 'sleep', AsyncMock())
    frames = [frame async for frame in streams.RunEvents(stream).follow(run, None)]
    assert len(frames) == 35
    assert all(not frame.startswith(':') for frame in frames)
    assert stream.read.await_count == 35


async def test_stream_periodically_reauthorizes_even_with_live_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.runs import streams
    from app.features.runs.entities import Run
    from app.features.runs.exceptions import RunNotFoundError

    run = Run(
        id=uuid4(),
        kind='work',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='test',
        origin_channel='web',
    )
    monkeypatch.setattr(streams, '_REFRESH_SECONDS', 0)
    refresh = AsyncMock(side_effect=RunNotFoundError('Run not found'))
    stream = MagicMock()
    stream.read = AsyncMock()
    with pytest.raises(RunNotFoundError):
        await anext(streams.RunEvents(stream).follow(run, None, refresh=refresh))
    stream.read.assert_not_awaited()


@pytest.mark.parametrize('missing', [False, True])
async def test_follow_gets_the_terminal_published_during_status_refresh(
    missing: bool,
) -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.features.runs.entities import Run
    from app.features.runs.streams import RunEvents

    run = Run(
        id=uuid4(),
        kind='turn',
        runtime='api',
        executors=(),
        payload=None,
        timeout_s=30,
        status='running',
        max_attempts=3,
        not_before=datetime.now(UTC),
        created_by='http:web',
        origin_channel='web',
    )
    stream = MagicMock()
    stale = Snapshot('running', False, 1, (), epoch='abc')
    stream.read = AsyncMock(return_value=None if missing else stale)
    frame = 'id: abc:2\nevent: done\ndata: {}\n\n'

    async def refresh() -> Run:
        stream.read.return_value = Snapshot('done', False, 2, (frame,), epoch='abc')
        return run.model_copy(update={'status': 'succeeded'})

    frames = RunEvents(stream).follow(run, 'abc:1', refresh=refresh)
    assert [item async for item in frames] == [frame]
