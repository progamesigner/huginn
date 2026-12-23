from abc import ABC, abstractmethod
from collections.abc import Mapping

from pydantic import JsonValue

from app.features.agents.entities import TurnScope

from .entities import (
    Asset,
    AssetDocument,
    AssetKind,
    AssetMeta,
    ConfigDocument,
    ConfigName,
    ConfigValid,
)


class AssetsServiceContract(ABC):
    @abstractmethod
    async def inventory(
        self,
        source: str,
        kind: AssetKind,
        scope: Mapping[str, JsonValue],
    ) -> tuple[AssetMeta, ...]: ...

    @abstractmethod
    async def load(
        self,
        source: str,
        kind: AssetKind,
        name: str,
        scope: Mapping[str, JsonValue],
    ) -> Asset | None: ...

    @abstractmethod
    async def read_one(
        self,
        source: str,
        path: str,
        scope: Mapping[str, JsonValue],
    ) -> AssetDocument | None: ...

    @abstractmethod
    async def read_config(
        self,
        source: str,
        name: ConfigName,
        turn: TurnScope,
    ) -> ConfigDocument: ...

    @abstractmethod
    def parse_config(self, content: str) -> dict[str, JsonValue]:
        """Parse new content by the rules `read_config` applies, or raise ValueError."""

    @abstractmethod
    async def write_config(
        self,
        source: str,
        name: ConfigName,
        turn: TurnScope,
        content: str,
        *,
        expected_version: str | None,
    ) -> ConfigValid: ...

    @abstractmethod
    def invalidate(self, source: str | None = None) -> None: ...
