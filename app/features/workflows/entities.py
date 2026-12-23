from typing import Annotated

from pydantic import Field, JsonValue

from app.contracts.workflows import WorkflowName, WorkflowStep
from app.core.schema import AppValue


class WorkflowMeta(AppValue):
    """What a source lists; `binding` is whatever it needs to load the same file again."""

    name: Annotated[str, Field(pattern=r'^[^\s/\\@]+$')]
    description: Annotated[str, Field(pattern=r'\S')]
    source: str
    path: str
    binding: dict[str, JsonValue] = Field(default_factory=dict)


class WorkflowFront(AppValue):
    name: Annotated[str | None, Field()] = None
    description: Annotated[str, Field(pattern=r'\S')]
    inputs: tuple[WorkflowName, ...] = ()
    steps: tuple[WorkflowStep, ...]


class Workflow(AppValue):
    name: str
    description: str
    inputs: tuple[str, ...]
    steps: tuple[WorkflowStep, ...]
    guidance: str
