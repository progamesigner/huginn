from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue

# NOTE: <machine>/<harness>/<account>; the machine is the runner that may claim it
EXECUTOR_PATTERN = r'^([a-z0-9-]+)/[a-z0-9-]+/[a-z0-9._-]+$'

type Executor = Annotated[str, Field(pattern=EXECUTOR_PATTERN)]


class JobOrigin(BaseModel):
    """The agent turn that queued a job; its tools act for the same agent and person."""

    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    agent: str
    actor: str
    channel: str
    chat: str
    account: str | None = None
    handle: str | None = None
    memory_scope: str | None = None


class WorkerTool(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    name: str
    description: str
    input_schema: dict[str, JsonValue]


class WorkerToolsContract(ABC):
    """The origin agent's own tools, lent to the job it queued."""

    @abstractmethod
    async def list(
        self,
        origin: JobOrigin,
    ) -> tuple[WorkerTool, ...]: ...

    @abstractmethod
    async def call(
        self,
        origin: JobOrigin,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> str: ...
