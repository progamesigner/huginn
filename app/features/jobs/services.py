import asyncio
import hmac
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Literal, override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import ChannelNotifierContract
from app.core.config.registry import HuginnConfig
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import RUNNERS
from .contracts import JobServiceContract
from .entities import ClaimedAttempt, Job, Lease, Outcome
from .exceptions import ForbiddenExecutorError, JobNotFoundError
from .repositories import JobRepository

LEASE = timedelta(seconds=90)
# NOTE: a missed NOTIFY or a job whose not_before just passed waits at most this long
POLL = 5.0


class Wakeup:
    """Lets waiting claims sleep until a job may be claimable."""

    event: asyncio.Event

    def __init__(self) -> None:
        self.event = asyncio.Event()

    def current(self) -> asyncio.Event:
        return self.event

    def fire(self) -> None:
        self.event.set()
        self.event = asyncio.Event()


class JobService(JobServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        notifier: ChannelNotifierContract | None,
        logger: Logger,
        wakeup: Wakeup,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.notifier = notifier
        self.logger = logger
        self.wakeup = wakeup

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
        expires_after: timedelta | None = None,
        idempotency_key: str | None = None,
        origin: tuple[str, str] | None = None,
    ) -> Job:
        expires_at = None
        if expires_after is not None:
            expires_at = (not_before or self.clock.now()) + expires_after
        async with self.database.transaction() as transaction:
            return await JobRepository(transaction, self.guid).create(
                kind,
                executors,
                payload,
                timeout_s=timeout_s,
                max_attempts=max_attempts,
                priority=priority,
                not_before=not_before,
                expires_at=expires_at,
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
    ) -> ClaimedAttempt | None:
        allowed = set(self.config.section(RUNNERS).root[runner].executors)
        if not executors or not set(executors) <= allowed:
            raise ForbiddenExecutorError(
                f'runner {runner!r} may only claim for {sorted(allowed)}',
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            # NOTE: taken before the query, so a NOTIFY during it is not lost
            woken = self.wakeup.current()
            async with self.database.transaction() as transaction:
                claimed = await JobRepository(transaction, self.guid).claim(
                    runner,
                    executors,
                    self.clock.now(),
                    LEASE,
                )
            remaining = deadline - loop.time()
            if claimed is not None or remaining <= 0:
                return claimed
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), min(remaining, POLL))

    @override
    async def renew(self, attempt: UUID, token: str) -> Lease:
        async with self.database.transaction() as transaction:
            lease = await JobRepository(transaction, self.guid).renew(
                attempt,
                token,
                self.clock.now(),
                LEASE,
            )
        if lease is None:
            raise JobNotFoundError(f'attempt {attempt} is not held with this token')
        return lease

    @override
    async def report(
        self,
        attempt: UUID,
        token: str,
        status: Literal['succeeded', 'failed'],
        *,
        result: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
    ) -> Outcome:
        async with self.database.transaction() as transaction:
            reported = await JobRepository(transaction, self.guid).report(
                attempt,
                token,
                status,
                self.clock.now(),
                result=result,
                error=error,
                retry_after=retry_after,
            )
        if reported is None:
            raise JobNotFoundError(f'attempt {attempt} is not held with this token')
        outcome, failed = reported
        if failed is not None:
            await self._tell_failed(failed)
        return outcome

    @override
    async def sweep(self) -> None:
        async with self.database.transaction() as transaction:
            failed = await JobRepository(transaction, self.guid).sweep(
                self.clock.now(),
            )
        for job in failed:
            await self._tell_failed(job)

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
            return await JobRepository(session, self.guid).running(token)

    @override
    async def notify(self, token: str, text: str) -> None:
        job = await self.running(token)
        if job is None:
            raise JobNotFoundError('no running attempt holds this token')
        if job.origin_channel is None or job.origin_chat is None:
            raise JobNotFoundError(f'job {job.id} has no conversation to notify')
        if self.notifier is None:
            raise JobNotFoundError('no channel can deliver notifications')
        await self.notifier.notify(job.origin_channel, job.origin_chat, text)

    async def _tell_failed(self, job: Job) -> None:
        if job.origin_channel is None or job.origin_chat is None or not self.notifier:
            return
        text = f'Job {job.kind} ({job.id}) failed: {job.error or "no reason given"}'
        # NOTE: the failure is already recorded; a lost message must not undo it
        try:
            await self.notifier.notify(job.origin_channel, job.origin_chat, text)
        except Exception:
            self.logger.exception('Could not report failed job %s', job.id)
