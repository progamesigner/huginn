import asyncio
import secrets
from collections.abc import AsyncGenerator
from contextlib import aclosing

from app.contracts.auth import ApiClient
from app.core.channels import conversation_channel
from app.core.exceptions import InvalidRequestError
from lib.observability import Logger
from lib.router import ServerSentEvent

from .entities import PingEvent, TurnEvent
from .exceptions import (
    IdempotencyConflictError,
    ReplayCapacityError,
    TurnNotFoundError,
)
from .presenters import NativePresenter, encode
from .runs import RUN_PREFIX
from .store import ReplayStore

_MAX_BYTES = 1024 * 1024
_BATCH = 256
_PING_SECONDS = 15
_POLL_SECONDS = 0.1
_CANCEL_WAIT_SECONDS = 10
_RESERVE_WAIT_SECONDS = 30
_BEATS_PER_LEASE = 3
_ENDINGS = {'done': 'done', 'error': 'error', 'cancelled': 'cancelled'}


def replay_owner(client: ApiClient) -> str:
    if client.asserted_user is None:
        raise InvalidRequestError('X-Huginn-User is required')
    return conversation_channel(client)


def _frame(event: str, data: dict[str, str]) -> str:
    return encode(ServerSentEvent(event=event, data=data))


class Fenced(Exception):
    pass


class ReplayTurn:
    task: asyncio.Task[None] | None
    heart: asyncio.Task[None] | None

    def __init__(
        self,
        identifier: str,
        owner: str,
        store: ReplayStore,
        logger: Logger,
    ) -> None:
        self.identifier = identifier
        self.owner = owner
        self.store = store
        self.logger = logger
        self.token = secrets.token_hex(16)
        self.changed = asyncio.Event()
        self.interrupted = False
        self.terminal = False
        self.task = None
        self.heart = None

    async def append(self, frame: str, ending: str = '') -> None:
        if self.terminal:
            return
        written = await self.store.append(self.identifier, self.token, frame, ending)
        if written < 0:
            raise Fenced
        self.terminal = bool(ending) or written == 0
        self.changed.set()

    async def produce(self, source: AsyncGenerator[TurnEvent]) -> None:
        size = 0
        presenter = NativePresenter(self.identifier)
        try:
            async with aclosing(source):
                async for event in source:
                    if isinstance(event, PingEvent):
                        continue
                    for message in presenter.present(event):
                        frame = encode(message)
                        size += len(frame.encode()) + 32
                        if size > _MAX_BYTES:
                            await self.error('Replay limit exceeded')
                            return
                        await self.append(frame, _ENDINGS.get(message.event, ''))
            await self.error('Turn failed')
        except asyncio.CancelledError:
            await self.close(
                'error' if self.interrupted else 'cancelled',
                _frame('error', {'message': 'Turn interrupted'})
                if self.interrupted
                else _frame('cancelled', {}),
            )
            raise
        except Fenced:
            self.logger.warning('Turn %s was taken over; stopping it', self.identifier)
        except Exception:
            self.logger.exception('Resumable turn failed')
            await self.close('error', _frame('error', {'message': 'Turn failed'}))
        finally:
            self.changed.set()
            if self.heart is not None:
                self.heart.cancel()

    async def error(self, message: str) -> None:
        await self.append(_frame('error', {'message': message}), 'error')

    # NOTE: closing is best effort -- a store that cannot be reached is left to the lease
    async def close(self, ending: str, frame: str) -> None:
        try:
            await self.append(frame, ending)
        except Fenced:
            pass
        except Exception:
            self.logger.exception('Could not close turn %s', self.identifier)

    async def beat(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                status = await self.store.beat(self.identifier, self.token)
            except Exception:
                self.logger.exception('Could not renew turn %s', self.identifier)
                continue
            if status == 1:
                continue
            if status < 0:
                self.terminal = True
            if self.task is not None and not self.task.done():
                self.task.cancel()
            return

    async def stop(self) -> None:
        if self.task is not None and not self.task.cancelling() and not self.terminal:
            self.task.cancel()
        if self.task is not None:
            await asyncio.gather(asyncio.shield(self.task), return_exceptions=True)

    async def interrupt(self) -> None:
        self.interrupted = True
        await self.stop()


class ReplayTurns:
    owned: dict[str, ReplayTurn]

    def __init__(
        self,
        store: ReplayStore,
        logger: Logger,
        *,
        poll: float = _POLL_SECONDS,
    ) -> None:
        self.owned = {}
        self.logger = logger
        self.poll = poll
        self.store = store

    async def start(
        self,
        identifier: str,
        owner: str,
        source: AsyncGenerator[TurnEvent],
        key: str | None = None,
    ) -> None:
        turn = ReplayTurn(identifier, owner, self.store, self.logger)
        if not await self.store.open(identifier, owner, turn.token, key):
            raise ReplayCapacityError('Too many retained chat turns')
        self.owned[identifier] = turn
        interval = self.store.lease.total_seconds() / _BEATS_PER_LEASE
        # NOTE: the heartbeat exists before the producer, which may end on its first step
        turn.heart = asyncio.create_task(turn.beat(interval))
        turn.task = asyncio.create_task(turn.produce(source), eager_start=True)
        turn.task.add_done_callback(lambda _task: self.owned.pop(identifier, None))

    async def reserve(
        self,
        client: ApiClient,
        key: str,
        fingerprint: str,
        identifier: str,
    ) -> str | None:
        """None when the caller now owns the key; otherwise the turn it already has."""
        owner = replay_owner(client)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _RESERVE_WAIT_SECONDS
        while True:
            found = await self.store.reserve(owner, key, fingerprint, identifier)
            if found.claimed:
                return None
            if found.fingerprint != fingerprint:
                raise IdempotencyConflictError(
                    'This Idempotency-Key was used with a different request',
                )
            if found.turn is not None:
                return found.turn
            while loop.time() < deadline:
                await asyncio.sleep(self.poll)
                pending = await self.store.peek(owner, key)
                if pending is None:
                    break
                if pending.fingerprint != fingerprint:
                    raise IdempotencyConflictError(
                        'This Idempotency-Key was used with a different request',
                    )
                if pending.turn is not None:
                    return pending.turn
            else:
                raise IdempotencyConflictError(
                    'The request with this Idempotency-Key is still being prepared',
                )

    async def forget(self, client: ApiClient, key: str, identifier: str) -> None:
        await self.store.forget(replay_owner(client), key, identifier)

    async def open(
        self,
        identifier: str,
        client: ApiClient,
        cursor: int,
    ) -> AsyncGenerator[str]:
        owner = replay_owner(client)
        found = await self.store.read(identifier, owner, cursor, 0)
        if found is None:
            raise TurnNotFoundError('Turn not found')
        if cursor > found.count:
            raise InvalidRequestError('Last-Event-ID exceeds the latest event')
        return self._follow(identifier, owner, cursor)

    async def _follow(
        self,
        identifier: str,
        owner: str,
        cursor: int,
    ) -> AsyncGenerator[str]:
        quiet = 0.0
        is_run = identifier.startswith(RUN_PREFIX)
        while True:
            local = self.owned.get(identifier)
            if local is not None:
                local.changed.clear()
            snapshot = await self.store.read(identifier, owner, cursor, _BATCH)
            if snapshot is None:
                return
            for frame in snapshot.frames:
                cursor += 1
                yield frame
            if snapshot.frames:
                quiet = 0.0
                continue
            if snapshot.state != 'running':
                return
            # NOTE: a run's stream ends only as the run does, so its readers wait instead
            if (
                not snapshot.alive
                and not is_run
                and await self.store.seal(
                    identifier,
                    'error',
                    _frame('error', {'message': 'Turn interrupted'}),
                )
            ):
                continue
            await self._idle(local)
            quiet += self.poll
            if quiet >= _PING_SECONDS:
                quiet = 0.0
                yield ': ping\n\n'

    async def _idle(self, local: ReplayTurn | None) -> None:
        if local is None:
            await asyncio.sleep(self.poll)
            return
        try:
            async with asyncio.timeout(self.poll):
                await local.changed.wait()
        except TimeoutError:
            pass

    async def cancel(self, identifier: str, client: ApiClient) -> None:
        if identifier.startswith(RUN_PREFIX):
            raise InvalidRequestError(
                'Cancel a run with PUT /v1/runs/{run}/cancellation',
            )
        owner = replay_owner(client)
        local = self.owned.get(identifier)
        if local is not None and local.owner == owner:
            await local.stop()
            return

        state = await self.store.cancel(identifier, owner)
        if state is None:
            raise TurnNotFoundError('Turn not found')
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CANCEL_WAIT_SECONDS
        while state == 'running' and loop.time() < deadline:
            # NOTE: an owner that is gone cannot honor this, so its turn is ended here
            found = await self.store.read(identifier, owner, 0, 0)
            if found is None or found.state != 'running':
                return
            if not found.alive and await self.store.seal(
                identifier,
                'cancelled',
                _frame('cancelled', {}),
            ):
                return
            await asyncio.sleep(self.poll)

    async def dispose(self) -> None:
        turns = list(self.owned.values())
        await asyncio.gather(*(turn.interrupt() for turn in turns))
        self.owned.clear()
