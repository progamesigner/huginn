from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import JsonValue

from .entities import ClaimedAttempt, Job, Lease, Outcome


class JobServiceContract(ABC):
    @abstractmethod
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
    ) -> Job: ...

    @abstractmethod
    def runner(self, token: str) -> str | None:
        """The runner a bearer token belongs to, if any."""

    @abstractmethod
    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        wait: float,
    ) -> ClaimedAttempt | None: ...

    @abstractmethod
    async def renew(self, attempt: UUID, token: str) -> Lease: ...

    @abstractmethod
    async def report(
        self,
        attempt: UUID,
        token: str,
        status: Literal['succeeded', 'failed'],
        *,
        result: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
    ) -> Outcome: ...

    @abstractmethod
    async def sweep(self) -> None:
        """End overdue attempts and expired jobs, and tell their chats."""

    @abstractmethod
    async def cancel(self, id: UUID) -> Job: ...

    @abstractmethod
    async def recent(self, limit: int = 20) -> list[Job]: ...

    @abstractmethod
    async def running(self, token: str) -> Job | None:
        """The job whose running attempt holds this token."""

    @abstractmethod
    async def notify(self, token: str, text: str) -> None: ...
