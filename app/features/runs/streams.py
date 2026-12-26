import asyncio
import json
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from uuid import UUID

from pydantic import JsonValue

from app.contracts.runs import RunStreamContract, RunStreamSnapshot
from app.core.exceptions import InternalServerError, InvalidRequestError
from app.core.schema import AppResponse, Collection
from app.core.streaming import SIGNALS

from .entities import Run
from .exceptions import StreamExpiredError

_CURSOR = re.compile(r'([A-Za-z0-9_-]{1,64}):(0|[1-9][0-9]{0,18})')
_TERMINAL = frozenset({'succeeded', 'failed', 'cancelled'})
_REFRESH_SECONDS = 5.0


class RunEventView(AppResponse):
    seq: str
    event: str
    data: dict[str, JsonValue]


def run_cursor(value: str | None) -> tuple[str | None, int]:
    if value is None:
        return None, 0
    matched = _CURSOR.fullmatch(value)
    if matched is None:
        raise InvalidRequestError('Invalid run event cursor')
    return str(matched[1]), int(matched[2])


def _check_cursor(
    snapshot: RunStreamSnapshot,
    epoch: str | None,
    sequence: int,
    run: UUID | None = None,
) -> None:
    if not snapshot.epoch or (epoch is not None and epoch != snapshot.epoch):
        raise StreamExpiredError('Run stream expired; read the run resource', run=run)
    if sequence > snapshot.count:
        raise InvalidRequestError('Run event cursor exceeds latest frame')


def _ended(run: Run) -> bool:
    if run.status == 'cancelled' and run.runtime == 'api':
        return run.finished_at is not None
    return run.status in _TERMINAL


def run_page(
    snapshot: RunStreamSnapshot,
    after: str | None,
    limit: int,
) -> Collection[RunEventView]:
    epoch, sequence = run_cursor(after)
    _check_cursor(snapshot, epoch, sequence)
    items = []
    for frame in snapshot.frames:
        fields = dict(
            line.split(': ', 1) for line in frame.splitlines() if ': ' in line
        )
        item_sequence = int(fields.get('id', '').rsplit(':', 1)[-1])
        if item_sequence <= sequence:
            continue
        items.append(
            RunEventView(
                seq=f'{snapshot.epoch}:{item_sequence}',
                event=fields.get('event', ''),
                data=json.loads(fields.get('data') or '{}'),
            ),
        )
    data = items[:limit]
    return Collection(
        data=data,
        next_cursor=data[-1].seq if len(items) > limit else None,
    )


class RunEvents:
    def __init__(self, stream: RunStreamContract) -> None:
        self.stream = stream

    async def snapshot(
        self,
        run: Run,
        after: str | None,
        limit: int,
        *,
        refresh: Callable[[], Awaitable[Run]] | None = None,
    ) -> tuple[Run, RunStreamSnapshot]:
        epoch, sequence = run_cursor(after)
        if run.origin_channel is None:
            raise StreamExpiredError('Run has no event stream', run=run.id)
        snapshot = await self.stream.read(
            str(run.id),
            run.origin_channel,
            sequence,
            limit + 1,
        )
        if (snapshot is None or not snapshot.alive) and refresh is not None:
            run = await refresh()
            # Settlement may have published an ending between the Redis read and the refresh.
            if _ended(run) and (snapshot is None or snapshot.state == 'running'):
                snapshot = await self.stream.read(
                    str(run.id),
                    run.origin_channel or '',
                    sequence,
                    limit + 1,
                )
        if snapshot is None:
            if epoch is not None or _ended(run):
                raise StreamExpiredError('Run stream expired', run=run.id)
            await self.stream.keep(str(run.id), run.origin_channel or '')
            snapshot = await self.stream.read(
                str(run.id),
                run.origin_channel or '',
                sequence,
                limit + 1,
            )
            if snapshot is None:
                raise InternalServerError('Run stream unavailable')
        _check_cursor(snapshot, epoch, sequence, run.id)
        return run, snapshot

    def project(
        self,
        run: Run,
        snapshot: RunStreamSnapshot,
        after: str | None,
        limit: int,
    ) -> Collection[RunEventView]:
        try:
            return run_page(snapshot, after, limit)
        except StreamExpiredError as error:
            raise StreamExpiredError(error.message, run=run.id) from error

    async def page(
        self,
        run: Run,
        after: str | None,
        limit: int,
        *,
        refresh: Callable[[], Awaitable[Run]] | None = None,
    ) -> Collection[RunEventView]:
        run, snapshot = await self.snapshot(run, after, limit, refresh=refresh)
        return self.project(run, snapshot, after, limit)

    async def follow(
        self,
        run: Run,
        after: str | None,
        *,
        refresh: Callable[[], Awaitable[Run]] | None = None,
        first: RunStreamSnapshot | None = None,
    ) -> AsyncGenerator[str]:
        cursor, quiet = after, 0
        refreshed_at = asyncio.get_running_loop().time()
        stream_key = f'run:stream:{run.id}'
        while True:
            if (
                refresh is not None
                and asyncio.get_running_loop().time() - refreshed_at >= _REFRESH_SECONDS
            ):
                run = await refresh()
                refreshed_at = asyncio.get_running_loop().time()
            with SIGNALS.subscribe(stream_key) as woke:
                if first is not None:
                    snapshot, first = first, None
                else:
                    run, snapshot = await self.snapshot(
                        run,
                        cursor,
                        100,
                        refresh=refresh,
                    )
                page = self.project(run, snapshot, cursor, 100)
                for item in page.data:
                    cursor = item.seq
                    yield f'id: {item.seq}\nevent: {item.event}\ndata: {json.dumps(item.data)}\n\n'
                if page.data:
                    quiet = 0
                _, consumed = run_cursor(cursor)
                if snapshot.count > consumed:
                    continue
                if snapshot.state != 'running' or (_ended(run) and not snapshot.alive):
                    return
                quiet += 1
                if quiet >= 30:
                    yield ': ping\n\n'
                    quiet = 0
                try:
                    await asyncio.wait_for(woke.wait(), timeout=0.5)
                except TimeoutError:
                    pass
