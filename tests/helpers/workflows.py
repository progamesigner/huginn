from collections.abc import Mapping
from typing import override

from pydantic import ValidationError

from app.features.agents.entities import TurnScope
from app.features.workflows.contracts import WorkflowSource
from app.features.workflows.documents import split_frontmatter, workflow_name
from app.features.workflows.entities import WorkflowMeta
from app.features.workflows.exceptions import WorkflowError
from lib.observability import Logger


class MemoryWorkflowSource(WorkflowSource):
    """Workflow files held in memory, by path."""

    def __init__(
        self,
        documents: Mapping[str, str],
        name: str = 'memory',
        *,
        logger: Logger,
    ) -> None:
        self.documents = documents
        self.name = name
        self.logger = logger.bind(component='workflows')

    @override
    async def inventory(
        self,
        agent: str,
        scope: TurnScope,
    ) -> tuple[WorkflowMeta, ...]:
        found = []
        for path, text in self.documents.items():
            try:
                front, _ = split_frontmatter(text)
                found.append(
                    WorkflowMeta.model_validate(
                        {
                            'name': workflow_name(path, front),
                            'description': front.get('description'),
                            'source': self.name,
                            'path': path,
                        },
                    ),
                )
            except WorkflowError, ValidationError:
                self.logger.warning('Skipping workflow with invalid metadata %s', path)
        return tuple(found)

    @override
    async def load(self, meta: WorkflowMeta) -> str | None:
        return self.documents.get(meta.path)
