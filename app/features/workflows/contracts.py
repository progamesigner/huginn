from abc import ABC, abstractmethod

from app.contracts.workflows import WorkflowStart
from app.core.history import ExternalSource
from app.features.agents.entities import TurnScope

from .entities import WorkflowMeta


class WorkflowSource(ABC):
    """Where workflow files come from."""

    @abstractmethod
    async def inventory(
        self,
        agent: str,
        scope: TurnScope,
    ) -> tuple[WorkflowMeta, ...]: ...

    @abstractmethod
    async def load(self, meta: WorkflowMeta) -> str | None:
        """The file's current text, or None when it is gone."""


class WorkflowCatalogServiceContract(ABC):
    @abstractmethod
    def enabled(self, agent: str) -> bool: ...

    @abstractmethod
    async def inventory(
        self,
        agent: str,
        scope: TurnScope,
    ) -> tuple[WorkflowMeta, ...]: ...

    @abstractmethod
    async def prepare(
        self,
        meta: WorkflowMeta,
        arguments: str,
        source: ExternalSource | None,
    ) -> WorkflowStart | None:
        """Read and validate the file; raises WorkflowError, or None when it is gone."""
