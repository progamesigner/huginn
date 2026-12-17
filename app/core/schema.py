from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, PlainSerializer


class AppRequest(BaseModel):
    model_config = ConfigDict(extra='ignore', frozen=True)


class AppResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra='forbid', frozen=True)


# NOTE: strict like the lib.llm values, so a domain value is the type it says it is
class AppEntity(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
        extra='forbid',
        frozen=True,
        strict=True,
    )


class AppValue(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


class Collection[T](AppResponse):
    data: list[T]
    next_cursor: str | None = None


def utc_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError('HTTP timestamps require a time zone')
    return value.astimezone(UTC).isoformat().replace('+00:00', 'Z')


type UTCTimestamp = Annotated[
    datetime,
    PlainSerializer(utc_timestamp, return_type=str, when_used='json'),
]
