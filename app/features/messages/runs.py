import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import override

from app.contracts.runs import RunEnding, RunFrame, RunStreamContract
from app.core.streaming import SIGNALS
from lib.observability import Logger
from lib.router import format_sse_event

from .store import RedisReplayStore, Snapshot

# NOTE: many sweeps (15s) long, so only a Huginn that stopped sweeping lets a run's stream lapse
LEASE = timedelta(seconds=180)
RETENTION = timedelta(hours=1)
INDEX = 'huginn:runs'
RUN_PREFIX = 'run-'
CAPACITY = 512


def stream_id(run: str) -> str:
    return f'{RUN_PREFIX}{run}'


def _decode(frame: str) -> RunFrame:
    """A frame as `encode` wrote it: one event line and one JSON data line."""
    fields = dict(line.split(': ', 1) for line in frame.splitlines() if ': ' in line)
    data = json.loads(fields.get('data') or '{}')
    return RunFrame(
        event=fields.get('event', ''),
        data=data if isinstance(data, dict) else {'value': data},
    )


class RunStream(RunStreamContract):
    """Run progress in Redis, under the stream id `run-<id>`."""

    store: RedisReplayStore
    logger: Logger

    def __init__(
        self,
        store: RedisReplayStore,
        logger: Logger,
        recover: Callable[[str, str], Awaitable[bool]] | None = None,
    ) -> None:
        self.recover = recover
        self.store = store
        self.logger = logger

    @override
    async def append(
        self,
        stream: str,
        owner: str,
        frames: Sequence[RunFrame],
        ending: RunEnding | None = None,
    ) -> int:
        identifier = stream_id(stream)
        last = len(frames) - 1
        opened = False
        for index, frame in enumerate(frames):
            encoded = format_sse_event(
                event=frame.event,
                data_str=json.dumps(frame.data, ensure_ascii=False),
            ).decode()
            close = (ending or '') if index == last else ''
            try:
                written = await self.store.append(
                    identifier,
                    identifier,
                    encoded,
                    close,
                    frame.checkpoint,
                )
                # NOTE: stream may not exist yet or lapsed under a live run; open once and retry
                if written == -1:
                    found = await self.store.read(identifier, owner, 0, 0)
                    if found is not None and found.state != 'running':
                        return len(frames)
                    if not opened and await self._open(identifier, owner):
                        opened = True
                        written = await self.store.append(
                            identifier,
                            identifier,
                            encoded,
                            close,
                            frame.checkpoint,
                        )
            except Exception:
                self.logger.exception('Could not stream an event of run %s', stream)
                return index
            # NOTE: the run's ending is already there, so what follows it has nowhere to go
            if written == 0:
                SIGNALS.notify(f'run:stream:{stream}')
                return len(frames)
            # A competing publisher already wrote this prefix. Never forward it twice.
            if written == -2:
                return index
            if written < 0:
                if not opened:
                    self.logger.warning(
                        'No room to stream run %s; its events wait',
                        stream,
                    )
                else:
                    self.logger.warning(
                        'Run %s lost its stream; its events wait',
                        stream,
                    )
                return index
        if frames:
            SIGNALS.notify(f'run:stream:{stream}')
        return len(frames)

    @override
    async def keep(self, stream: str, owner: str) -> None:
        identifier = stream_id(stream)
        found = await self.store.read(identifier, owner, 0, 0)
        if found is not None and found.state != 'running':
            return
        if (
            found is None
            or not found.alive
            or await self.store.beat(
                identifier,
                identifier,
            )
            < 0
        ):
            await self._open(identifier, owner)

    async def _open(self, identifier: str, owner: str) -> bool:
        """Open the stream, or resume a lapsed one where it was; an ended one stays ended."""
        # NOTE: only Huginn writes after checking the attempt token, so one token per run
        return await self.store.open(identifier, owner, identifier, keep=True)

    @override
    async def read(
        self,
        stream: str,
        owner: str,
        after: int,
        limit: int,
    ) -> Snapshot | None:
        identifier = stream_id(stream)
        found = await self.store.read(identifier, owner, after, limit)
        if self.recover is not None and (
            found is None or (found.state == 'running' and not found.alive)
        ):
            # A run can commit its ending before the stream publisher wakes.
            await self.recover(stream, owner)
            found = await self.store.read(identifier, owner, after, limit)
        return found

    @override
    async def recent(
        self,
        stream: str,
        owner: str,
        limit: int,
    ) -> tuple[RunFrame, ...]:
        identifier = stream_id(stream)
        found = await self.store.read(identifier, owner, 0, 0)
        if found is None:
            return ()
        tail = await self.store.read(
            identifier,
            owner,
            max(found.count - limit, 0),
            limit,
        )
        return () if tail is None else tuple(map(_decode, tail.frames))
