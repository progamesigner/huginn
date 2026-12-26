from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.contracts.runs import ExecutorTarget
from app.core.schema import AppResponse, UTCTimestamp
from app.core.targets import TargetRequest

from .entities import ScheduleStatus


class CreateSchedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: TargetRequest | None = None
    agent: Annotated[str, Field(min_length=1)]
    prompt: Annotated[str, Field(min_length=1, max_length=8000)]
    timezone: str = 'UTC'
    at: AwareDatetime | None = None
    rrule: Annotated[str | None, Field(min_length=1)] = None
    cron: Annotated[str | None, Field(min_length=1)] = None
    executor: ExecutorTarget | None = None
    kind: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r'^[a-z0-9._:-]+$'),
    ] = 'turn'
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2

    @model_validator(mode='after')
    def recurrence(self) -> Self:
        if 'kind' not in self.model_fields_set and self.executor is not None:
            self.kind = 'prompt'
        if sum(value is not None for value in (self.at, self.rrule, self.cron)) != 1:
            raise ValueError('provide exactly one of at, rrule or cron')
        return self


class PatchSchedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: TargetRequest | None = None
    agent: Annotated[str | None, Field(min_length=1)] = None
    prompt: Annotated[str | None, Field(min_length=1, max_length=8000)] = None
    timezone: str | None = None
    at: AwareDatetime | None = None
    rrule: Annotated[str | None, Field(min_length=1)] = None
    cron: Annotated[str | None, Field(min_length=1)] = None
    executor: ExecutorTarget | None = None
    kind: Annotated[
        str | None,
        Field(min_length=1, max_length=64, pattern=r'^[a-z0-9._:-]+$'),
    ] = None
    timeout_s: Annotated[int | None, Field(ge=1, le=86400)] = None
    max_attempts: Annotated[int | None, Field(ge=1, le=10)] = None
    status: Literal['active', 'paused'] | None = None

    @model_validator(mode='after')
    def changes(self) -> Self:
        if not self.model_fields_set or any(
            getattr(self, field) is None
            for field in self.model_fields_set - {'executor'}
        ):
            raise ValueError('provide changes; only executor may be null')
        if len(self.model_fields_set & {'at', 'rrule', 'cron'}) > 1:
            raise ValueError('provide at most one of at, rrule or cron')
        return self


class ScheduleView(AppResponse):
    id: UUID
    target: TargetRequest
    agent: str
    prompt: str
    rrule: str
    timezone: str
    status: ScheduleStatus
    next_run_at: UTCTimestamp | None
    executor: ExecutorTarget | None
    kind: str
    timeout_s: int
    max_attempts: int
    created_at: UTCTimestamp
