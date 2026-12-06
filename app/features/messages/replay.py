import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing

from app.contracts.auth import ApiClient
from app.core.channels import conversation_channel
from app.core.exceptions import InvalidRequestError
from lib.observability import Logger
from lib.router import ServerSentEvent

from .entities import PingEvent, TurnEvent
from .exceptions import ReplayCapacityError, TurnNotFoundError
from .presenters import NativePresenter, encode

_MAX_TURNS = 128
_MAX_BYTES = 1024 * 1024
_RETENTION_SECONDS = 300


def replay_owner(client: ApiClient) -> str:
    if client.asserted_user is None:
        raise InvalidRequestError('X-Huginn-User is required')
    return conversation_channel(client)


class ReplayTurn:
    frames: list[str]
    task: asyncio.Task[None] | None
    expiry: asyncio.TimerHandle | None

    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.frames = []
        self.changed = asyncio.Event()
        self.finished = False
        self.terminal = False
        self.task = None
        self.expiry = None

    def append(self, frame: str, *, terminal: bool) -> None:
        if self.terminal:
            return
        self.terminal = terminal
        self.frames.append(f'id: {len(self.frames) + 1}\n{frame}')
        self.changed.set()

    async def produce(
        self,
        identifier: str,
        source: AsyncGenerator[TurnEvent],
        logger: Logger,
    ) -> None:
        size = 0
        presenter = NativePresenter(identifier)
        try:
            async with aclosing(source):
                async for event in source:
                    if isinstance(event, PingEvent):
                        continue
                    for message in presenter.present(event):
                        frame = encode(message)
                        size += len(frame.encode()) + 32
                        if size > _MAX_BYTES:
                            self.error('Replay limit exceeded')
                            return
                        self.append(frame, terminal=message.event in ('done', 'error'))
        except asyncio.CancelledError:
            self.append(
                encode(ServerSentEvent(event='cancelled', data={})),
                terminal=True,
            )
            raise
        except Exception:
            logger.exception('Resumable turn failed')
            self.error('Turn failed')
        finally:
            self.finished = True
            self.changed.set()

    def error(self, message: str) -> None:
        self.append(
            encode(ServerSentEvent(event='error', data={'message': message})),
            terminal=True,
        )

    async def read(self, cursor: int) -> AsyncGenerator[str]:
        while True:
            while cursor < len(self.frames):
                frame = self.frames[cursor]
                cursor += 1
                yield frame
            if self.finished:
                return
            self.changed.clear()
            try:
                async with asyncio.timeout(15):
                    await self.changed.wait()
            except TimeoutError:
                yield ': ping\n\n'

    async def stop(self) -> None:
        if self.task is not None and not self.task.cancelling() and not self.terminal:
            self.task.cancel()
        if self.task is not None:
            await asyncio.gather(asyncio.shield(self.task), return_exceptions=True)


class ReplayTurns:
    turns: dict[str, ReplayTurn]

    def __init__(self, logger: Logger) -> None:
        self.turns = {}
        self.logger = logger

    def start(
        self,
        identifier: str,
        owner: str,
        source: AsyncGenerator[TurnEvent],
    ) -> ReplayTurn:
        if len(self.turns) >= _MAX_TURNS:
            raise ReplayCapacityError('Too many retained chat turns')
        turn = ReplayTurn(owner)
        self.turns[identifier] = turn
        loop = asyncio.get_running_loop()
        turn.task = asyncio.create_task(
            turn.produce(identifier, source, self.logger),
            eager_start=True,
        )

        def expire(_task: asyncio.Task[None]) -> None:
            turn.expiry = loop.call_later(
                _RETENTION_SECONDS,
                self.turns.pop,
                identifier,
                None,
            )

        turn.task.add_done_callback(expire)
        return turn

    def get(self, identifier: str, client: ApiClient) -> ReplayTurn:
        owner = replay_owner(client)
        turn = self.turns.get(identifier)
        if turn is None or turn.owner != owner:
            raise TurnNotFoundError('Turn not found')
        return turn

    async def dispose(self) -> None:
        turns = list(self.turns.values())
        await asyncio.gather(*(turn.stop() for turn in turns))
        for turn in turns:
            if turn.expiry is not None:
                turn.expiry.cancel()
        self.turns.clear()
