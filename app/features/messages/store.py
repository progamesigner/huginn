import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast, override

from lib.redis import RedisContract

from .exceptions import IdempotencyConflictError

_RESOURCES = Path(__file__).parent / 'resources'
_PREFIX = 'huginn:turn'
_INDEX = 'huginn:turns'
_RECORD = 'huginn:idem'
_PENDING = timedelta(seconds=120)
_RETENTION = timedelta(seconds=300)
_LEASE = timedelta(seconds=6)
_CAPACITY = 128


def _script(name: str) -> str:
    common = (_RESOURCES / 'common.lua').read_text(encoding='utf-8')
    body = (_RESOURCES / f'{name}.lua').read_text(encoding='utf-8')
    return f'{common}\n{body}'


def _milliseconds(span: timedelta) -> int:
    return max(round(span / timedelta(milliseconds=1)), 1)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# NOTE: an unset field and a pending one (empty) both mean there is no turn yet
def _optional(value: object) -> str | None:
    return None if value is None else _text(value) or None


@dataclass(frozen=True)
class Snapshot:
    state: str
    alive: bool
    count: int
    frames: tuple[str, ...]


@dataclass(frozen=True)
class Reservation:
    claimed: bool
    fingerprint: str | None = None
    turn: str | None = None


class ReplayStore(ABC):
    lease: timedelta

    @abstractmethod
    async def open(
        self,
        identifier: str,
        owner: str,
        token: str,
        key: str | None,
    ) -> bool:
        """Create a running turn; False when the store is at capacity."""

    @abstractmethod
    async def append(
        self,
        identifier: str,
        token: str,
        frame: str,
        ending: str,
    ) -> int:
        """1 appended, 0 already ended, -1 the token no longer holds the turn."""

    @abstractmethod
    async def beat(
        self,
        identifier: str,
        token: str,
        lease: timedelta | None = None,
    ) -> int:
        """1 alive, 0 alive and cancellation requested, -1 the token lost the turn."""

    @abstractmethod
    async def read(
        self,
        identifier: str,
        owner: str,
        cursor: int,
        limit: int,
    ) -> Snapshot | None: ...

    @abstractmethod
    async def seal(self, identifier: str, ending: str, frame: str) -> bool: ...

    @abstractmethod
    async def cancel(self, identifier: str, owner: str) -> str | None:
        """Ask the owner to stop; the turn's state, or None if it is not the caller's."""

    @abstractmethod
    async def reserve(
        self,
        owner: str,
        key: str,
        fingerprint: str,
        identifier: str,
    ) -> Reservation: ...

    @abstractmethod
    async def peek(self, owner: str, key: str) -> Reservation | None: ...

    @abstractmethod
    async def forget(self, owner: str, key: str, identifier: str) -> None: ...


def record_name(owner: str, key: str) -> str:
    digest = hashlib.sha256(json.dumps([owner, key]).encode()).hexdigest()
    return f'{_RECORD}:{digest}'


class RedisReplayStore(ReplayStore):
    def __init__(
        self,
        redis: RedisContract,
        *,
        capacity: int = _CAPACITY,
        lease: timedelta = _LEASE,
        retention: timedelta = _RETENTION,
        index: str | None = None,
    ) -> None:
        self.capacity = capacity
        self.lease = lease
        self.redis = redis
        self.retention = retention
        self.index = _INDEX if index is None else index
        self.scripts = {
            name: _script(name)
            for name in (
                'append',
                'beat',
                'cancel',
                'forget',
                'open',
                'read',
                'reserve',
                'seal',
            )
        }

    @override
    async def open(
        self,
        identifier: str,
        owner: str,
        token: str,
        key: str | None,
        *,
        keep: bool = False,
    ) -> bool:
        """Open the turn; with keep, a lapsed one resumes after the events it already has."""
        opened = await self._run(
            'open',
            self._keys(identifier),
            owner,
            token,
            _milliseconds(self.lease),
            _milliseconds(self.retention),
            self.capacity,
            identifier,
            '' if key is None else record_name(owner, key),
            '1' if keep else '',
        )
        if opened == -1:
            raise IdempotencyConflictError(
                'This request no longer owns the Idempotency-Key',
            )
        return bool(opened)

    @override
    async def append(
        self,
        identifier: str,
        token: str,
        frame: str,
        ending: str,
    ) -> int:
        return cast(
            int,
            await self._run(
                'append',
                self._keys(identifier),
                token,
                frame,
                ending,
                _milliseconds(self.retention),
                identifier,
            ),
        )

    @override
    async def beat(
        self,
        identifier: str,
        token: str,
        lease: timedelta | None = None,
    ) -> int:
        return cast(
            int,
            await self._run(
                'beat',
                self._keys(identifier),
                token,
                _milliseconds(self.lease if lease is None else lease),
                _milliseconds(self.retention),
                identifier,
            ),
        )

    @override
    async def read(
        self,
        identifier: str,
        owner: str,
        cursor: int,
        limit: int,
    ) -> Snapshot | None:
        found = await self._run(
            'read',
            self._keys(identifier)[:3],
            owner,
            cursor,
            limit,
        )
        if not found:
            return None

        state, alive, count, frames = cast(list[object], found)
        return Snapshot(
            state=_text(state),
            alive=bool(alive),
            count=cast(int, count),
            frames=tuple(_text(frame) for frame in cast(list[object], frames)),
        )

    @override
    async def seal(self, identifier: str, ending: str, frame: str) -> bool:
        sealed = await self._run(
            'seal',
            self._keys(identifier),
            ending,
            frame,
            _milliseconds(self.retention),
            identifier,
        )
        return bool(sealed)

    @override
    async def cancel(self, identifier: str, owner: str) -> str | None:
        state = await self._run('cancel', [self._keys(identifier)[0]], owner)
        return None if not state else _text(state)

    @override
    async def reserve(
        self,
        owner: str,
        key: str,
        fingerprint: str,
        identifier: str,
    ) -> Reservation:
        found = cast(
            list[object],
            await self._run(
                'reserve',
                [record_name(owner, key)],
                fingerprint,
                _milliseconds(_PENDING),
                identifier,
            ),
        )
        if found[0]:
            return Reservation(claimed=True)

        return Reservation(
            claimed=False,
            fingerprint=_optional(found[1]),
            turn=_optional(found[2]),
        )

    @override
    async def peek(self, owner: str, key: str) -> Reservation | None:
        async with self.redis.connect() as client:
            fields = await client.hmget(record_name(owner, key), ['fp', 'turn'])
        if fields[0] is None:
            return None

        return Reservation(
            claimed=False,
            fingerprint=_text(fields[0]),
            turn=_optional(fields[1]),
        )

    @override
    async def forget(self, owner: str, key: str, identifier: str) -> None:
        await self._run('forget', [record_name(owner, key)], identifier)

    def _keys(self, identifier: str) -> list[str]:
        base = f'{_PREFIX}:{identifier}'
        return [f'{base}:meta', f'{base}:events', f'{base}:lease', self.index]

    async def _run(self, name: str, keys: list[str], *args: str | int) -> object:
        async with self.redis.connect() as client:
            script = client.register_script(self.scripts[name])
            return await script(keys=keys, args=list(args))
