from typing import Annotated, Literal

from pydantic import Field

from app.core.executors import ExecutorChoices
from app.features.runs.entities import RunNotify
from app.features.tools.config import ToolConfig


class RunsToolConfig(ToolConfig):
    kind: Annotated[Literal['runs'], Field()]
    # None permits all configured runners; an empty list permits reads and cancellation only.
    executors: Annotated[ExecutorChoices | None, Field()] = None
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    notify: Annotated[RunNotify, Field()] = 'finish'
    max_chars: Annotated[int, Field(gt=0)] = 8000
