import secrets
from datetime import timedelta
from pathlib import Path
from typing import cast

from app.contracts.runs import RunCheckpoint
from app.contracts.runs import RunStreamSnapshot as Snapshot
from lib.redis import RedisContract

_RESOURCES = Path(__file__).parent / 'resources'
_PREFIX = 'huginn:turn'
_INDEX = 'huginn:runs'
_RETENTION = timedelta(hours=1)
_LEASE = timedelta(seconds=180)
_CAPACITY = 512


def _script(name: str) -> str:
    common = (_RESOURCES / 'common.lua').read_text(encoding='utf-8')
    body = (_RESOURCES / f'{name}.lua').read_text(encoding='utf-8')
    return f'{common}\n{body}'


def _milliseconds(span: timedelta) -> int:
    return max(round(span / timedelta(milliseconds=1)), 1)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class RedisReplayStore:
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
                'open',
                'read',
            )
        }

    async def open(
        self,
        identifier: str,
        owner: str,
        token: str,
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
            '1' if keep else '',
            secrets.token_hex(16),
        )
        return bool(opened)

    async def append(
        self,
        identifier: str,
        token: str,
        frame: str,
        ending: str,
        checkpoint: RunCheckpoint | None = None,
    ) -> int:
        keys = self._keys(identifier)
        extra: tuple[str, int] | tuple[()] = ()
        if checkpoint is not None:
            keys.append(checkpoint.key)
            extra = (str(checkpoint.sequence), checkpoint.ttl_ms)
        return cast(
            int,
            await self._run(
                'append',
                keys,
                token,
                frame,
                ending,
                _milliseconds(self.retention),
                identifier,
                *extra,
            ),
        )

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

        state, alive, count, frames, *epoch = cast(list[object], found)
        return Snapshot(
            epoch=_text(epoch[0]) if epoch and epoch[0] else '',
            state=_text(state),
            alive=bool(alive),
            count=cast(int, count),
            frames=tuple(_text(frame) for frame in cast(list[object], frames)),
        )

    def _keys(self, identifier: str) -> list[str]:
        base = f'{_PREFIX}:{identifier}'
        return [f'{base}:meta', f'{base}:events', f'{base}:lease', self.index]

    async def _run(self, name: str, keys: list[str], *args: str | int) -> object:
        async with self.redis.connect() as client:
            script = client.register_script(self.scripts[name])
            return await script(keys=keys, args=list(args))
