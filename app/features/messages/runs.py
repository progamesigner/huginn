import json
from collections.abc import Sequence
from datetime import timedelta
from typing import override

from app.contracts.runs import RunEnding, RunFrame, RunStreamContract
from lib.observability import Logger
from lib.router import ServerSentEvent

from .presenters import encode
from .store import RedisReplayStore

# NOTE: many sweeps (15s) long, so only a Huginn that stopped sweeping lets a run's stream lapse
LEASE = timedelta(seconds=180)
RETENTION = timedelta(hours=1)
# NOTE: runs count against their own capacity, never against live chat turns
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
    """A run's events in the chat turn replay store, under the turn id `run-<id>`."""

    store: RedisReplayStore
    logger: Logger

    def __init__(self, store: RedisReplayStore, logger: Logger) -> None:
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
        found = await self.store.read(identifier, owner, 0, 0)
        if found is not None and found.state != 'running':
            return len(frames)
        if (found is None or not found.alive) and not await self._open(
            identifier,
            owner,
        ):
            self.logger.warning('No room to stream run %s; its events wait', stream)
            return 0
        last = len(frames) - 1
        for index, frame in enumerate(frames):
            encoded = encode(ServerSentEvent(event=frame.event, data=frame.data))
            close = (ending or '') if index == last else ''
            try:
                written = await self.store.append(
                    identifier,
                    identifier,
                    encoded,
                    close,
                )
                # NOTE: the stream lapsed under a live run; resume it rather than drop the event
                if written < 0 and await self._open(identifier, owner):
                    written = await self.store.append(
                        identifier,
                        identifier,
                        encoded,
                        close,
                    )
            except Exception:
                self.logger.exception('Could not stream an event of run %s', stream)
                return index
            # NOTE: the run's ending is already there, so what follows it has nowhere to go
            if written == 0:
                return len(frames)
            if written < 0:
                self.logger.warning('Run %s lost its stream; its events wait', stream)
                return index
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
        return await self.store.open(identifier, owner, identifier, None, keep=True)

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
