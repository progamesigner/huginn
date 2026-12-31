from abc import ABC, abstractmethod
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundMessage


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
    async def brief(
        self,
        run: UUID,
        transaction: AsyncSession | None = None,
    ) -> str | None:
        """What the agent of this run has to know about its task and the open ones."""

    @abstractmethod
    async def sweep(self) -> None:
        """End the tasks that ran out of time, and send the digests that are due."""


class WorkControlContract(ABC):
    """How a person ends work without a model."""

    @abstractmethod
    async def stop(
        self,
        message: InboundMessage,
        account: UUID | None,
        id: UUID | None = None,
    ) -> None:
        """End the topic's work, or one run or task of the chat, and answer the message.

        What would start the work again ends with it: the sender's tasks, their schedules
        and the callback URLs. A recurring schedule without a task is only paused.
        """
