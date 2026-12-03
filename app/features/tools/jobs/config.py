from typing import Annotated, Literal

from pydantic import Field

from app.contracts.jobs import Executor
from app.features.jobs.entities import JobNotify
from app.features.tools.config import ToolConfig


class JobsToolConfig(ToolConfig):
    kind: Annotated[Literal['jobs'], Field()]
    # NOTE: where this agent may queue work; empty lets it only list, read and cancel
    executors: Annotated[tuple[Executor, ...], Field()] = ()
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2
    notify: Annotated[JobNotify, Field()] = 'finish'
    max_chars: Annotated[int, Field(gt=0)] = 8000
