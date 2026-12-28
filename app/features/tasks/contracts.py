from abc import abstractmethod
from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from app.contracts.runs import RunOrigin
from app.contracts.tasks import TaskLifecycleContract, WorkControlContract

from .entities import (
    Digest,
    Task,
    TaskChanges,
    TaskDetail,
    TaskDraft,
    TaskStatus,
    WaitingItem,
)


class TaskServiceContract(TaskLifecycleContract, WorkControlContract):
    """The tasks of a chat; `origin` is the verified identity of the acting turn."""

    @abstractmethod
    async def create(
        self,
        origin: RunOrigin,
        draft: TaskDraft,
        *,
        suggested: bool,
    ) -> Task:
        """A task, asked about on a card first when it is only suggested.

        A turn that no person started can only suggest, whatever it asks for.
        """

    @abstractmethod
    async def update(self, origin: RunOrigin, id: UUID, changes: TaskChanges) -> Task:
        """Change an open task; without a person in the turn only its summary."""

    @abstractmethod
    async def complete(self, origin: RunOrigin, id: UUID, summary: str) -> Task:
        """End the task, or ask the person to confirm it when it needs their review."""

    @abstractmethod
    async def answer(self, origin: RunOrigin, id: UUID, *, approved: bool) -> Task:
        """Apply what the person said in words in place of the card's buttons."""

    @abstractmethod
    async def cancel(self, origin: RunOrigin, id: UUID, reason: str) -> Task:
        """End the task, its schedules, its card and its background runs."""

    @abstractmethod
    async def get(self, id: UUID) -> Task:
        """Any chat's task, for a caller that then checks who may see it."""

    @abstractmethod
    async def close(self, id: UUID, account: UUID | None = None) -> Task:
        """End the task and all its work for a client that may; repeating it is safe."""

    @abstractmethod
    async def detail(self, channel: str, chat: str, id: UUID) -> TaskDetail: ...

    @abstractmethod
    async def page(
        self,
        channel: str,
        chat: str | None,
        *,
        agents: Collection[str] | None = None,
        statuses: Collection[TaskStatus] = (),
        before: tuple[datetime, UUID] | None = None,
        limit: int = 20,
    ) -> tuple[Task, ...]:
        """The tasks of a chat, or of all chats of a channel, newest first."""

    @abstractmethod
    async def digest(self, account: UUID | None) -> Digest:
        """When the person gets the daily list of what waits; the default if unset."""

    @abstractmethod
    async def set_digest(self, account: UUID, at: str | None) -> Digest:
        """Send the person the daily list at this time of their day, or never."""

    @abstractmethod
    async def waiting(self, channel: str, chat: str) -> tuple[WaitingItem, ...]:
        """What waits for the person in every topic of the chat."""
