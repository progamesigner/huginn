from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import override
from unittest.mock import AsyncMock, MagicMock

from app.features.messages.exceptions import IdempotencyConflictError
from app.features.messages.store import ReplayStore, Reservation, Snapshot
from lib.redis import RedisContract


class FakeScript:
    client: FakeClient
    script: str

    def __init__(self, client: FakeClient, script: str) -> None:
        self.client = client
        self.script = script

    async def __call__(
        self,
        keys: Sequence[str] | None = None,
        args: Sequence[object] | None = None,
    ) -> object:
        self.client.evaluated.append(
            (self.script, tuple(keys or ()), tuple(args or ())),
        )
        return self.client.outcomes.pop(0) if self.client.outcomes else 1


class FakeClient:
    evaluated: list[tuple[str, tuple[str, ...], tuple[object, ...]]]
    outcomes: list[object]
    writes: list[tuple[str, bytes, bool, int | None]]

    def __init__(self, outcomes: Sequence[object] = ()) -> None:
        self.evaluated = []
        self.outcomes = list(outcomes)
        self.writes = []

    async def set(
        self,
        key: str,
        value: bytes,
        *,
        nx: bool = False,
        px: int | None = None,
    ) -> bool | None:
        self.writes.append((key, value, nx, px))
        return True

    async def get(self, key: str) -> bytes | None:
        return None

    async def mget(self, keys: Sequence[str]) -> list[bytes | None]:
        return [None] * len(keys)

    def register_script(self, script: str) -> FakeScript:
        return FakeScript(self, script)


def make_redis(client: FakeClient) -> MagicMock:
    connection = MagicMock()
    connection.__aenter__ = AsyncMock(return_value=client)
    connection.__aexit__ = AsyncMock(return_value=False)

    redis = MagicMock(spec=RedisContract)
    redis.connect.return_value = connection
    return redis


@dataclass
class _Turn:
    owner: str
    lease: str | None
    state: str = 'running'
    cancel: bool = False
    events: list[str] = field(default_factory=list)

    def push(self, frame: str) -> None:
        self.events.append(f'id: {len(self.events) + 1}\n{frame}')


# NOTE: the same rules as the redis scripts, for tests that only need one process
class MemoryReplayStore(ReplayStore):
    def __init__(self, capacity: int = 128) -> None:
        self.capacity = capacity
        self.lease = timedelta(seconds=6)
        self.turns = dict[str, _Turn]()
        self.records = dict[tuple[str, str], dict[str, str]]()

    def lapse(self, identifier: str) -> None:
        self.turns[identifier].lease = None

    @override
    async def open(
        self,
        identifier: str,
        owner: str,
        token: str,
        key: str | None,
    ) -> bool:
        if key is not None:
            record = self.records.get((owner, key))
            if record is None or record['claim'] != identifier or record['turn']:
                raise IdempotencyConflictError(
                    'This request no longer owns the Idempotency-Key',
                )
        if len(self.turns) >= self.capacity:
            return False
        self.turns[identifier] = _Turn(owner=owner, lease=token)
        if key is not None and (owner, key) in self.records:
            self.records[owner, key]['turn'] = identifier
        return True

    @override
    async def append(
        self,
        identifier: str,
        token: str,
        frame: str,
        ending: str,
    ) -> int:
        turn = self.turns[identifier]
        if turn.lease != token:
            return -1
        if turn.state != 'running':
            return 0
        turn.push(frame)
        if ending:
            turn.state = ending
            turn.lease = None
        return 1

    @override
    async def beat(
        self,
        identifier: str,
        token: str,
        lease: timedelta | None = None,
    ) -> int:
        turn = self.turns[identifier]
        if turn.lease != token:
            return -1
        return 0 if turn.cancel else 1

    @override
    async def read(
        self,
        identifier: str,
        owner: str,
        cursor: int,
        limit: int,
    ) -> Snapshot | None:
        turn = self.turns.get(identifier)
        if turn is None or turn.owner != owner:
            return None
        return Snapshot(
            state=turn.state,
            alive=turn.lease is not None,
            count=len(turn.events),
            frames=tuple(turn.events[cursor : cursor + limit]),
        )

    @override
    async def seal(self, identifier: str, ending: str, frame: str) -> bool:
        turn = self.turns[identifier]
        if turn.state != 'running' or turn.lease is not None:
            return False
        turn.push(frame)
        turn.state = ending
        return True

    @override
    async def cancel(self, identifier: str, owner: str) -> str | None:
        turn = self.turns.get(identifier)
        if turn is None or turn.owner != owner:
            return None
        if turn.state == 'running':
            turn.cancel = True
        return turn.state

    @override
    async def reserve(
        self,
        owner: str,
        key: str,
        fingerprint: str,
        identifier: str,
    ) -> Reservation:
        record = self.records.get((owner, key))
        if record is None:
            self.records[owner, key] = {
                'fp': fingerprint,
                'claim': identifier,
                'turn': '',
            }
            return Reservation(claimed=True)
        return Reservation(
            claimed=False,
            fingerprint=record['fp'],
            turn=record['turn'] or None,
        )

    @override
    async def peek(self, owner: str, key: str) -> Reservation | None:
        record = self.records.get((owner, key))
        if record is None:
            return None
        return Reservation(
            claimed=False,
            fingerprint=record['fp'],
            turn=record['turn'] or None,
        )

    @override
    async def forget(self, owner: str, key: str, identifier: str) -> None:
        record = self.records.get((owner, key))
        if record is not None and record['claim'] == identifier and not record['turn']:
            del self.records[owner, key]
