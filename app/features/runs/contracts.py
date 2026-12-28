from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ReplyArtifact
from app.contracts.runs import RunFrame
from app.features.blobs.entities import Blob

from .entities import (
    Artifact,
    ClaimedAttempt,
    FailureReason,
    Lease,
    Outcome,
    Published,
    Run,
    RunDetail,
    RunEvent,
    RunPage,
    RunScope,
    RunSpec,
    RunStatus,
    Schedule,
    ScheduleSpec,
    Steer,
)


class RunServiceContract(ABC):
    @abstractmethod
    async def create(self, scope: RunScope, spec: RunSpec) -> tuple[Run, bool]:
        """The run, and whether this call created it rather than found it."""

    @abstractmethod
    async def list(
        self,
        scope: RunScope,
        *,
        statuses: Sequence[RunStatus] = (),
        kind: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> RunPage: ...

    @abstractmethod
    async def get(self, scope: RunScope, id: UUID, wait: float = 0) -> RunDetail:
        """The run; with wait, held until it finishes or the seconds pass."""

    @abstractmethod
    async def recent(
        self,
        scope: RunScope,
        id: UUID,
        limit: int = 5,
    ) -> tuple[RunFrame, ...]:
        """The run's latest events, oldest first, for one who may read the run."""

    @abstractmethod
    async def cancel(self, scope: RunScope, id: UUID) -> Run: ...

    @abstractmethod
    async def stop(self, session: AsyncSession, scope: RunScope, id: UUID) -> Run:
        """Cancel within the caller's transaction; hand the run to `stopped` after it."""

    @abstractmethod
    async def stopped(self, run: Run) -> None:
        """Close the stream of a run whose cancellation has been committed."""

    @abstractmethod
    def runner(self, token: str) -> str | None: ...

    @abstractmethod
    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        wait: float,
        hung_up: Callable[[], Awaitable[bool]] | None = None,
    ) -> ClaimedAttempt | None:
        """The next run for these executors, or None once `hung_up` says so."""

    @abstractmethod
    async def steer(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID | None = None,
        *,
        forwarded: bool = False,
        steer_id: UUID | None = None,
    ) -> Steer: ...

    @abstractmethod
    async def follow_up(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID,
        message_id: str,
    ) -> Run:
        """Carry the task of an ended run on, for the person that both belong to."""

    @abstractmethod
    async def renew(
        self,
        attempt: UUID,
        token: str,
        consumed: Sequence[UUID] = (),
    ) -> Lease: ...

    @abstractmethod
    async def report(
        self,
        attempt: UUID,
        token: str,
        status: Literal['succeeded', 'failed'],
        *,
        output: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
        reason: FailureReason | None = None,
        scope: Literal['executor', 'model'] = 'executor',
    ) -> Outcome: ...

    @abstractmethod
    async def publish(
        self,
        attempt: UUID,
        token: str,
        events: Sequence[RunEvent],
    ) -> Published: ...

    @abstractmethod
    async def fetch(self, attempt: UUID, token: str, blob: UUID) -> Blob:
        """A file the run may read, its bytes loaded, under the name it was given."""

    @abstractmethod
    async def attach(
        self,
        attempt: UUID,
        token: str,
        mime: str,
        data: bytes,
        name: str | None = None,
    ) -> Artifact:
        """Keep a file the run made, for the run and the client that queued it."""

    @abstractmethod
    async def artifacts(self, run: UUID) -> tuple[ReplyArtifact, ...]:
        """The files the run's attempts made, oldest first."""

    @abstractmethod
    async def sweep(self) -> None: ...

    @abstractmethod
    async def running(self, token: str) -> Run | None: ...

    @abstractmethod
    async def notify(self, token: str, text: str) -> None: ...


class ScheduleServiceContract(ABC):
    def prepare(
        self,
        scope: RunScope,
        spec: ScheduleSpec,
        *,
        timing: tuple[datetime, datetime | None] | None = None,
    ) -> tuple[ScheduleSpec, datetime | None]:
        raise NotImplementedError('schedule validation is unavailable')

    @abstractmethod
    async def for_conversation(self, scope: RunScope) -> list[Schedule]: ...

    @abstractmethod
    async def save(
        self,
        scope: RunScope,
        spec: ScheduleSpec,
        id: UUID | None = None,
    ) -> Schedule: ...

    @abstractmethod
    async def delete(self, scope: RunScope, id: UUID) -> None: ...

    @abstractmethod
    async def resume(
        self,
        scope: RunScope,
        account: UUID | None,
        id: UUID | None = None,
    ) -> tuple[Schedule, ...]:
        """Let the person's paused schedules of the topic, or one of the chat, run again.

        A schedule with no occurrence left is completed instead.
        """

    @abstractmethod
    async def dispatch(self) -> None: ...
