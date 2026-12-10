from collections.abc import Sequence
from datetime import timedelta
from typing import override

from app.contracts.jobs import RunEnding, RunFrame, RunStreamContract
from lib.observability import Logger
from lib.router import ServerSentEvent

from .presenters import encode
from .store import RedisReplayStore

# NOTE: past a lost runner lease (90s), so only a dead attempt lets its stream lapse
LEASE = timedelta(seconds=180)
RETENTION = timedelta(hours=1)
# NOTE: runs count against their own capacity, never against live chat turns
INDEX = 'huginn:runs'
CAPACITY = 512


def stream_id(run: str) -> str:
    return f'run-{run}'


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
    ) -> None:
        identifier = stream_id(stream)
        # NOTE: only Huginn writes after checking the attempt token, so one token per run
        token = identifier
        found = await self.store.read(identifier, owner, 0, 0)
        if (found is None or found.state != 'running') and not await self.store.open(
            identifier,
            owner,
            token,
            None,
        ):
            self.logger.warning('No room to stream run %s; dropping its events', stream)
            return
        last = len(frames) - 1
        for index, frame in enumerate(frames):
            written = await self.store.append(
                identifier,
                token,
                encode(ServerSentEvent(event=frame.event, data=frame.data)),
                (ending or '') if index == last else '',
            )
            # NOTE: the stream lapsed under a live run; start it over rather than drop it
            if written < 0 and await self.store.open(identifier, owner, token, None):
                await self.store.append(
                    identifier,
                    token,
                    encode(ServerSentEvent(event=frame.event, data=frame.data)),
                    (ending or '') if index == last else '',
                )

    @override
    async def touch(self, stream: str) -> None:
        identifier = stream_id(stream)
        await self.store.beat(identifier, identifier)
