from abc import ABC, abstractmethod
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class TaskLifecycleContract(ABC):
    """What runs and answered cards need from the tasks they belong to."""

    @abstractmethod
    async def settle(
        self,
        session: AsyncSession,
        task: UUID,
        account: UUID,
        *,
        approved: bool,
    ) -> None:
        """Apply a person's answer to a review card, in the answer's own transaction."""

    @abstractmethod
    async def brief(self, run: UUID) -> str | None:
        """What the agent of this run has to know about its task and the open ones."""

    @abstractmethod
    async def sweep(self) -> None:
        """End the tasks that ran out of time, and send the digests that are due."""
