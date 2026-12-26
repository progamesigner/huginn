from typing import Annotated, Literal

from pydantic import Field, field_validator

from app.contracts.runs import ExecutorTarget
from app.core.executors import unique_executor_targets
from app.features.runs.entities import RunNotify
from app.features.tools.config import ToolConfig

type RunExecutor = Literal['huginn'] | ExecutorTarget


class RunsToolConfig(ToolConfig):
    kind: Annotated[Literal['runs'], Field()]
    # None permits Huginn and all runners; an empty list permits reads and cancellation only.
    executors: Annotated[tuple[RunExecutor, ...] | None, Field()] = None
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    notify: Annotated[RunNotify, Field()] = 'finish'
    max_chars: Annotated[int, Field(gt=0)] = 8000

    @field_validator('executors')
    @classmethod
    def unique(
        cls,
        values: tuple[RunExecutor, ...] | None,
    ) -> tuple[RunExecutor, ...] | None:
        if values:
            if values.count('huginn') > 1:
                raise ValueError('duplicate executor: huginn')
            unique_executor_targets([value for value in values if value != 'huginn'])
        return values
