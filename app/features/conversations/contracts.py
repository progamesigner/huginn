from abc import ABC, abstractmethod
from collections.abc import Mapping
from uuid import UUID

from pydantic import JsonValue

from .entities import ConversationAnchor


class ConversationServiceContract(ABC):
    @abstractmethod
    async def compact(self, channel: str, chat: str) -> bool: ...

    @abstractmethod
    async def reset(self, channel: str, chat: str) -> bool: ...


class ConversationAnchorServiceContract(ABC):
    @abstractmethod
    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        *,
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
