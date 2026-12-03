from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from pydantic import JsonValue

from .entities import ClaimedJob, Job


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
    ) -> ClaimedJob | None: ...

    @abstractmethod
    async def heartbeat(self, id: UUID, token: str) -> Job: ...

    @abstractmethod
    async def finish(
        self,
        id: UUID,
        token: str,
        *,
        succeeded: bool,
        result: JsonValue = None,
        error: str | None = None,
    ) -> Job: ...

    @abstractmethod
    async def cancel(self, id: UUID) -> Job: ...

    @abstractmethod
    async def recent(self, limit: int = 20) -> list[Job]: ...

    @abstractmethod
    async def running(self, token: str) -> Job | None:
        """The running job a worker token was issued for."""

    @abstractmethod
    async def notify(self, token: str, text: str) -> None: ...
