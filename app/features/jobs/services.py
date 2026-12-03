import asyncio
import hmac
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import ChannelNotifierContract
from app.core.config.registry import HuginnConfig
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .config import RUNNERS
from .contracts import JobServiceContract
from .entities import ClaimedJob, Job
from .exceptions import ForbiddenExecutorError, JobNotFoundError
from .repositories import JobRepository

LEASE = timedelta(seconds=90)
_POLL = 1.0


class JobService(JobServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        notifier: ChannelNotifierContract | None,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.notifier = notifier

    @override
    async def create(
        self,
        kind: str,
        executors: Sequence[str],
        payload: JsonValue,
        *,
        timeout_s: int,
        max_attempts: int = 2,
        priority: int = 0,
        not_before: datetime | None = None,
        idempotency_key: str | None = None,
        origin: tuple[str, str] | None = None,
    ) -> Job:
        async with self.database.transaction() as transaction:
            return await JobRepository(transaction, self.guid).create(
                kind,
                executors,
                payload,
                timeout_s=timeout_s,
                max_attempts=max_attempts,
                priority=priority,
                not_before=not_before,
                idempotency_key=idempotency_key,
                origin=origin,
            )

    @override
    def runner(self, token: str) -> str | None:
        for name, runner in self.config.section(RUNNERS).root.items():
            if hmac.compare_digest(runner.token.get_secret_value(), token):
                return name
        return None

    @override
    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        wait: float,
    ) -> ClaimedJob | None:
        allowed = set(self.config.section(RUNNERS).root[runner].executors)
        if not executors or not set(executors) <= allowed:
            raise ForbiddenExecutorError(
                f'runner {runner!r} may only claim for {sorted(allowed)}',
            )

        deadline = asyncio.get_running_loop().time() + wait
        while True:
            async with self.database.transaction() as transaction:
                repository = JobRepository(transaction, self.guid)
                now = self.clock.now()
                await repository.expire(now)
                claimed = await repository.claim(executors, now, LEASE)
            if claimed is not None or asyncio.get_running_loop().time() >= deadline:
                return claimed
            await asyncio.sleep(_POLL)

    @override
    async def heartbeat(self, id: UUID, token: str) -> Job:
        async with self.database.transaction() as transaction:
            job = await JobRepository(transaction, self.guid).heartbeat(
                id,
                token,
                self.clock.now(),
                LEASE,
            )
        if job is None:
            raise JobNotFoundError(f'job {id} is not held with this token')
        return job

    @override
    async def finish(
        self,
        id: UUID,
        token: str,
        *,
        succeeded: bool,
        result: JsonValue = None,
        error: str | None = None,
    ) -> Job:
        async with self.database.transaction() as transaction:
            job = await JobRepository(transaction, self.guid).finish(
                id,
                token,
                'succeeded' if succeeded else 'failed',
                self.clock.now(),
                result=result,
                error=error,
            )
        if job is None:
            raise JobNotFoundError(f'job {id} is not held with this token')
        return job

    @override
    async def cancel(self, id: UUID) -> Job:
        async with self.database.transaction() as transaction:
            job = await JobRepository(transaction, self.guid).cancel(
                id,
                self.clock.now(),
            )
        if job is None:
            raise JobNotFoundError(f'job {id} does not exist')
        return job

    @override
    async def recent(self, limit: int = 20) -> list[Job]:
        async with self.database.session() as session:
            return await JobRepository(session, self.guid).recent(limit)

    @override
    async def running(self, token: str) -> Job | None:
        async with self.database.session() as session:
            job = await JobRepository(session, self.guid).by_token(token)
        return job if job is not None and job.status == 'running' else None

    @override
    async def notify(self, token: str, text: str) -> None:
        job = await self.running(token)
        if job is None:
            raise JobNotFoundError('no running job holds this token')
        if job.origin_channel is None or job.origin_chat is None:
            raise JobNotFoundError(f'job {job.id} has no conversation to notify')
        if self.notifier is None:
            raise JobNotFoundError('no channel can deliver notifications')
        await self.notifier.notify(job.origin_channel, job.origin_chat, text)
