from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue

# NOTE: opaque to Huginn; a runner names what it can run and Huginn only matches names
EXECUTOR_PATTERN = r'^\S{1,200}$'

type Executor = Annotated[str, Field(pattern=EXECUTOR_PATTERN)]


class JobOrigin(BaseModel):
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
    # NOTE: the executor that answered, which need not be the first preference
    executor: str | None = None


class DelegatedTurnError(Exception):
    """The remote agent failed the turn; the message is safe to show the person."""


# NOTE: not frozen: raising sets __traceback__, which a frozen dataclass refuses
@dataclass
class RunnerUnavailableError(Exception):
    """No executor took the turn: all were resting, or none claimed it in time."""

    reason: str
    # NOTE: when the first executor comes back, if a rate limit said so
    retry_at: datetime | None = None


class TurnDelegateContract(ABC):
    @abstractmethod
    async def run(
        self,
        origin: JobOrigin,
        executors: Sequence[str],
        prompt: str,
        *,
        instructions: str | None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
    ) -> DelegatedTurn: ...


class ScheduledTurnContract(ABC):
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
