from abc import ABC, abstractmethod
from collections.abc import Mapping
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from .entities import ConversationAnchor, InteractionAnchor


class ConversationServiceContract(ABC):
    async def prepare(
        self,
        channel: str,
        chat: str,
        agent: str,
        thread_key: str = '',
    ) -> None:
        return None

    @abstractmethod
    async def compact(self, channel: str, chat: str, thread_key: str = '') -> bool: ...

    @abstractmethod
    async def reset(self, channel: str, chat: str, thread_key: str = '') -> bool: ...


class ConversationAnchorServiceContract(ABC):
    @abstractmethod
    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        *,
        event_id: UUID | None = None,
        agent: str | None = None,
        context: Mapping[str, JsonValue] | None = None,
    ) -> UUID: ...

    @abstractmethod
    async def lookup(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
    ) -> ConversationAnchor | None: ...

    @abstractmethod
    async def messages(
        self,
        channel: str,
        chat: str,
        kind: str,
        context: Mapping[str, JsonValue],
    ) -> tuple[str, ...]: ...


class InteractionAnchorServiceContract(ABC):
    @abstractmethod
    async def prepare(self, session: AsyncSession, channel: str, chat: str) -> UUID: ...

    @abstractmethod
    async def conversation_id(
        self,
        session: AsyncSession,
        channel: str,
        chat: str,
    ) -> UUID | None: ...

    @abstractmethod
    async def attach(
        self,
        session: AsyncSession,
        conversation: UUID,
        identifier: UUID,
        agent: str | None,
        context: Mapping[str, JsonValue],
        *,
        event_id: UUID | None = None,
    ) -> None: ...

    @abstractmethod
    async def find(
        self,
        session: AsyncSession,
        *,
        identifier: UUID | None = None,
        anchor: UUID | None = None,
    ) -> tuple[InteractionAnchor, ...]: ...

    @abstractmethod
    async def delivered(
        self,
        session: AsyncSession,
        identifier: UUID,
        external: str,
    ) -> None: ...

    @abstractmethod
    async def detach(
        self,
        session: AsyncSession,
        identifier: UUID,
        *,
        preserve_reply: bool,
    ) -> None: ...
