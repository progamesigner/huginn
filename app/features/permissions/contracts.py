from abc import ABC, abstractmethod
from collections.abc import Mapping

from pydantic import JsonValue

from app.features.agents.entities import TurnScope

from .entities import ConfigKind, DocumentKey, PersonalDocument, StoredDocument


class DocumentStore(ABC):
    """The last valid documents, which outlive a restart."""

    @abstractmethod
    async def find(self, key: DocumentKey) -> StoredDocument | None: ...

    @abstractmethod
    async def save(
        self,
        key: DocumentKey,
        value: dict[str, JsonValue] | None,
        version: str | None,
        *,
        seen: int,
    ) -> bool:
        """Replace revision `seen` (0 for no row); False when it is no longer that."""


class DocumentServiceContract(ABC):
    """The documents people keep in their libraries to configure their own turns."""

    @abstractmethod
    async def read(
        self,
        kind: ConfigKind,
        scope: TurnScope,
    ) -> tuple[PersonalDocument, ...]:
        """One document for every person in the turn who has a library for it."""

    @abstractmethod
    def parse(self, kind: ConfigKind, content: str) -> dict[str, JsonValue] | None:
        """A new document as a later read would parse it, or None when it is not valid."""

    @abstractmethod
    async def replace(
        self,
        document: PersonalDocument,
        value: dict[str, JsonValue],
    ) -> None:
        """Write over exactly the document that was read, or raise."""

    @abstractmethod
    async def forget(self, document: PersonalDocument) -> None:
        """Stop applying the copy of a file that is gone."""


class HookDisclosureServiceContract(ABC):
    @abstractmethod
    def receives(self) -> str:
        """What a hook that a document defines is given, for the approval card."""

    @abstractmethod
    def cleaned(self, value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
        """A hooks document that may be stored, or None when it is not valid."""
