import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from starlette.types import Message

from app.contracts.channels import ChannelReplyContract
from app.contracts.runs import STOPPED, RunClaim
from app.features.agents.entities import TranscriptExecution, TurnRequest
from tests.helpers.event_execution import execution, run_client
from tests.helpers.http_api import StreamingTurns, events


@pytest.mark.parametrize(
    ('turns', 'names'),
    [
        (StreamingTurns(), ['routed', 'delta', 'delta', 'done']),
        (StreamingTurns(ending='timeout'), ['routed', 'delta', 'delta', 'error']),
        (StreamingTurns('half an ', fail=True), ['routed', 'delta', 'error']),
    ],
)
async def test_accepted_run_streams_its_lifecycle_and_partial_failures(
    turns: StreamingTurns,
    names: list[str],
) -> None:
    async with execution(turns) as (service, task, lock, run):
        await task
        async with run_client(service, run) as (_, client):
            path = f'/v1/runs/{run.id}/events'
            response = await client.get(path, headers={'Accept': 'text/event-stream'})
            assert response.status_code == 200
            assert response.headers['cache-control'] == 'no-store'
            assert response.headers['x-accel-buffering'] == 'no'
            assert [name for name, _ in events(response.text)] == names
            page = await client.get(path)
            assert [frame['event'] for frame in page.json()['data']] == names
            resumed = await client.get(
                path,
                headers={'Last-Event-ID': f'epoch:{len(names)}'},
            )
            assert resumed.json()['data'] == []
        lock.release.assert_awaited_once()
        assert service.locks == set()
        assert len(turns.requests) == 1
        assert isinstance(service.runs, MagicMock)
        if turns.fail:
            service.runs.finish.assert_awaited_once_with(
                RunClaim(run=run.id, number=1),
                'failed',
                'Execution failed',
            )


async def test_shutdown_fails_an_accepted_run_and_publishes_its_terminal_frame() -> (
    None
):
    started = asyncio.Event()
    stopped = asyncio.Event()
    turns = StreamingTurns()

    async def handle(request: TurnRequest, reply: ChannelReplyContract) -> None:
        await reply.on_text('first')
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    turns.handle = AsyncMock(side_effect=handle)
    async with execution(turns) as (service, task, lock, run):
        await started.wait()
        await service.dispose()
        assert task.cancelled()
        assert stopped.is_set()
        assert isinstance(service.runs, MagicMock)
        service.runs.finish.assert_awaited_once_with(
            RunClaim(run=run.id, number=1),
            'failed',
            STOPPED,
        )
        lock.release.assert_awaited_once()
        assert service.locks == set()
        async with run_client(service, run) as (_, client):
            page = await client.get(f'/v1/runs/{run.id}/events')
        assert [frame['event'] for frame in page.json()['data']] == [
            'delta',
            'cancelled',
        ]


async def test_disconnected_run_reader_can_resume_without_restarting_the_producer() -> (
    None
):
    started, proceed, stopped, delivered = (asyncio.Event() for _ in range(4))
    turns = StreamingTurns()

    async def handle(request: TurnRequest, reply: ChannelReplyContract) -> None:
        await reply.on_text('first')
        started.set()
        try:
            await proceed.wait()
            await reply.on_text('second')
            await reply.finish()
        finally:
            stopped.set()

    turns.handle = AsyncMock(side_effect=handle)
    async with execution(turns) as (service, task, lock, run):
        await started.wait()
        async with run_client(service, run) as (app, client):
            path = f'/v1/runs/{run.id}/events'
            scope = {
                'type': 'http',
                'asgi': {'version': '3.0'},
                'http_version': '1.1',
                'method': 'GET',
                'scheme': 'http',
                'path': path,
                'raw_path': path.encode(),
                'query_string': b'',
                'root_path': '',
                'headers': [(b'host', b'huginn'), (b'accept', b'text/event-stream')],
                'client': ('127.0.0.1', 12345),
                'server': ('huginn', 80),
            }

            async def receive() -> Message:
                await delivered.wait()
                return {'type': 'http.disconnect'}

            async def send(message: Message) -> None:
                if b'first' in message.get('body', b''):
                    delivered.set()

            async with asyncio.timeout(2):
                await app(scope, receive, send)
            assert delivered.is_set()
            assert not task.done()
            assert not stopped.is_set()
            lock.release.assert_not_awaited()
            proceed.set()
            await task
            resumed = await client.get(
                path,
                headers={'Accept': 'text/event-stream', 'Last-Event-ID': 'epoch:1'},
            )
            assert [name for name, _ in events(resumed.text)] == ['delta', 'done']
            assert 'first' not in resumed.text
            assert json.loads(events(resumed.text)[0][1]) == {'text': 'second'}
            whole = await client.get(path)
            assert [frame['event'] for frame in whole.json()['data']] == [
                'delta',
                'delta',
                'done',
            ]
            assert stopped.is_set()
            turns.handle.assert_awaited_once()
            lock.release.assert_awaited_once()


async def test_cancelling_the_accepted_run_stops_the_native_model_and_ends_its_stream() -> (
    None
):
    from collections.abc import AsyncIterator

    from lib.llm import CompletionChunk, CompletionRequest
    from tests.unit.app.features.agents.test_agent_runner import StallingLLM
    from tests.unit.app.features.agents.test_turn_handler import (
        FakeLocalRuns,
        FakeStore,
        request,
        tracked_handler,
    )

    runs = FakeLocalRuns()
    runs.claim = RunClaim(run=uuid4(), number=1)
    llm = StallingLLM('partial answer')
    started = asyncio.Event()
    stream = llm.stream

    def begin(request: CompletionRequest) -> AsyncIterator[CompletionChunk]:
        started.set()
        return stream(request)

    llm.stream = MagicMock(side_effect=begin)
    turns = tracked_handler(llm, runs)
    accepted = request('hello').model_copy(
        update={
            'execution': TranscriptExecution(
                conversation_id=UUID(int=1),
                first_seq=1,
                claim=runs.claim,
            ),
        },
    )
    assert isinstance(turns.store, FakeStore)
    turns.store.inputs = {UUID(int=1): accepted.prompts}
    turns.store.targets[UUID(int=1)] = (accepted.channel, accepted.chat)
    async with (
        execution(turns, accepted) as (service, task, lock, run),
        asyncio.timeout(2),
    ):
        await started.wait()
        runs.cancel = True
        await task
        async with run_client(service, run) as (_, client):
            page = await client.get(f'/v1/runs/{run.id}/events')
        names = [frame['event'] for frame in page.json()['data']]
        assert names[-1] == 'cancelled'
        assert 'done' not in names
        assert runs.started == []
        assert runs.ended == [('cancelled', None)]
        assert len(llm.requests) == 1
        lock.release.assert_awaited_once()
        assert service.locks == set()


async def test_run_progress_budget_stops_a_busy_native_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('app.features.messages.event_reply._MAX_BYTES', 512)
    turns = StreamingTurns(*['x' * 100] * 1024)
    async with execution(turns) as (service, task, lock, run), asyncio.timeout(2):
        await task
        async with run_client(service, run) as (_, client):
            response = await client.get(f'/v1/runs/{run.id}/events')
        frames = response.json()['data']
        assert frames[-1]['event'] == 'error'
        assert len(frames) < 10
        assert isinstance(service.runs, MagicMock)
        service.runs.finish.assert_awaited_once_with(
            RunClaim(run=run.id, number=1),
            'failed',
            'Execution failed',
        )
        lock.release.assert_awaited_once()
