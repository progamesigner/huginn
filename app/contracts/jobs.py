from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue

# NOTE: opaque to Huginn; a runner names what it can run and Huginn only matches names
EXECUTOR_PATTERN = r'^\S{1,200}$'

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
    display_name: str | None = None
    memory_scope: str | None = None
    bindings: tuple[tuple[str, str, str], ...] = ()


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


class DelegatedTurn(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    text: str
    # NOTE: False when the turn ran out of time; the job is cancelled by then
    completed: bool = True


class DelegatedTurnError(Exception):
    """The remote agent failed the turn; the message is safe to show the person."""


class TurnDelegateContract(ABC):
    """Runs an agent turn as a job on a runner instead of in Huginn's own loop."""

    @abstractmethod
    async def run(
        self,
        origin: JobOrigin,
        executor: str,
        prompt: str,
        *,
        instructions: str | None,
        resume: bool,
        timeout_s: int,
    ) -> DelegatedTurn: ...


class ScheduledTurnContract(ABC):
    """Runs a scheduled native agent turn outside the jobs feature."""

    @abstractmethod
    def enabled(self) -> bool: ...

    @abstractmethod
    def accepts(self, agent: str) -> bool: ...

    @abstractmethod
    async def run(
        self,
        agent: str,
        channel: str,
        chat: str,
        prompt: str,
        origin: JobOrigin | None,
    ) -> None: ...
