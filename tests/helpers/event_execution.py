import asyncio
import json
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
from fastapi import FastAPI

from app.contracts.auth import ApiClient
from app.contracts.runs import (
    RunClaim,
    RunEnding,
    RunFrame,
    RunStreamContract,
    RunStreamSnapshot,
)
from app.core.dependencies import Provide
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.messages.events import EventHTTP
from app.features.runs import endpoints
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import Run, RunDetail, RunScope
from lib.observability import Logger
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.logging import make_logger


@asynccontextmanager
async def execution(
    turns: TurnServiceContract,
    request: TurnRequest | None = None,
    stream_override: RunStreamContract | None = None,
) -> AsyncGenerator[tuple[EventHTTP, asyncio.Task[None], MagicMock, Run]]:
    run = Run(
        id=request.execution.run_id
        if request and request.execution and request.execution.run_id
        else uuid4(),
        kind='turn',
        executors=(),
        payload=None,
        timeout_s=60,
        status='running',
        max_attempts=1,
        not_before=datetime.now(UTC),
        created_by='http:web',
        origin_channel=request.channel if request else 'web',
    )
    stream = MagicMock(spec=RunStreamContract)
    frames = list[str]()
    state = 'running'

    async def append(
        identifier: str,
        owner: str,
        batch: Sequence[RunFrame],
        ending: RunEnding | None = None,
    ) -> int:
        nonlocal state
        assert identifier == str(run.id)
        assert owner == run.origin_channel
        for frame in batch:
            frames.append(
                f'id: epoch:{len(frames) + 1}\nevent: {frame.event}\n'
                f'data: {json.dumps(frame.data)}\n\n',
            )
        state = ending or state
        return len(batch)

    async def read(
        identifier: str,
        owner: str,
        after: int,
        limit: int,
    ) -> RunStreamSnapshot:
        assert identifier == str(run.id)
        assert owner == run.origin_channel
        return RunStreamSnapshot(
            state,
            state == 'running',
            len(frames),
            tuple(frames[after : after + limit]),
            epoch='epoch',
        )

    stream.append = AsyncMock(side_effect=append)
    stream.read = AsyncMock(side_effect=read)
    service = object.__new__(EventHTTP)
    service.turns = turns
    service.stream = stream_override or stream
    service.runs = MagicMock()
    service.runs.finish = AsyncMock()
    service.blobs = MemoryBlobs()
    service.logger = make_logger()
    lock = MagicMock()
    lock.release = AsyncMock()

    @asynccontextmanager
    async def renew() -> AsyncGenerator[None]:
        yield

    lock.renew = renew
    service.locks = {lock}
    request = request or TurnRequest(
        channel='web',
        chat='thread',
        policy=RoutingPolicy(agent='scout'),
        prompts=(TurnPrompt(text='hello', actor='service:web'),),
    )
    task = asyncio.create_task(
        service.execute(
            request,
            RunClaim(run=run.id, number=1),
            lock,
            ApiClient(key='web', agents=frozenset()),
        ),
    )
    service.tasks = {task}
    try:
        yield service, task, lock, run
    finally:
        await service.dispose()


@asynccontextmanager
async def run_client(
    service: EventHTTP,
    run: Run,
) -> AsyncGenerator[tuple[FastAPI, httpx2.AsyncClient]]:
    app = FastAPI()
    app.include_router(endpoints.router)
    app.dependency_overrides[endpoints._scope] = lambda: RunScope(
        creator=run.created_by,
        executors=None,
        channel=run.origin_channel,
    )
    runs = MagicMock(spec=RunServiceContract)
    runs.get = AsyncMock(return_value=RunDetail(run=run, attempts=()))
    app.dependency_overrides[Provide(RunServiceContract)] = lambda: runs
    app.state.container = MagicMock()
    app.state.container.resolve.side_effect = {
        RunStreamContract: service.stream,
        Logger: make_logger(),
    }.__getitem__
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app),
        base_url='http://huginn',
    ) as client:
        yield app, client
