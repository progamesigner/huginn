import math
import re
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field

_DURATION_PATTERN = re.compile(
    r'^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)\s*$',
    re.IGNORECASE,
)
_DURATION_UNITS = {
    'ms': 0.001,
    's': 1.0,
    'm': 60.0,
    'h': 3600.0,
    'd': 86400.0,
}

_SIZE_PATTERN = re.compile(
    r'^\s*(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|kib|mib|gib)\s*$',
    re.IGNORECASE,
)
_SIZE_UNITS = {
    'b': 1,
    'kb': 1000,
    'mb': 1000**2,
    'gb': 1000**3,
    'kib': 1024,
    'mib': 1024**2,
    'gib': 1024**3,
}

_STATIC_BINDINGS = frozenset(
    {
        'account',
        'account.id',
        'account.handle',
        'account.display_name',
        'actor',
        'agent',
        'agent.name',
        'channel',
        'chat',
        'conversation.channel',
        'conversation.chat_id',
        'handle',
        'memory_scope',
    },
)
_VAR_BINDING_PATTERN = re.compile(r'^vars\.([A-Za-z0-9_][A-Za-z0-9_-]*)$')
_SERVICE_BINDING_PATTERN = re.compile(
    r'^binding\.([a-z0-9][a-z0-9_-]*)\.([a-z0-9][a-z0-9_-]*)$',
)


def parse_duration(value: object) -> float:
    if isinstance(value, bool):
        raise TypeError('duration cannot be a boolean')
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        match = _DURATION_PATTERN.match(value)
        if match is None:
            raise ValueError(
                f'invalid duration {value!r}; use a number of seconds or e.g. 30s, 5m, 2h, 7d',
            )
        seconds = float(match.group(1)) * _DURATION_UNITS[match.group(2).lower()]
    else:
        raise TypeError(f'invalid duration type {type(value).__name__}')

    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('duration must be a positive finite value')
    return seconds


def parse_byte_size(value: object) -> int:
    if isinstance(value, bool):
        raise TypeError('byte size cannot be a boolean')
    if isinstance(value, int):
        total = value
    elif isinstance(value, str):
        match = _SIZE_PATTERN.match(value)
        if match is None:
            raise ValueError(
                f'invalid byte size {value!r}; use bytes or e.g. 512KB, 2MB, 1GB',
            )
        total = int(float(match.group(1)) * _SIZE_UNITS[match.group(2).lower()])
    else:
        raise TypeError(f'invalid byte size type {type(value).__name__}')

    if total <= 0:
        raise ValueError('byte size must be positive')
    return total


def validate_binding_expr(value: str) -> str:
    if (
        value in _STATIC_BINDINGS
        or _SERVICE_BINDING_PATTERN.match(value)
        or _VAR_BINDING_PATTERN.fullmatch(value)
    ):
        return value
    raise ValueError(
        f'unknown binding expression {value!r}; use e.g. account.handle, '
        'vars.<name>, binding.<service>.<key>, or conversation.chat_id',
    )


def parse_service_binding(expr: str) -> tuple[str, str] | None:
    if expr == 'memory_scope':
        return ('muninn', 'user')
    match = _SERVICE_BINDING_PATTERN.match(expr)
    if match is None:
        return None
    return (str(match.group(1)), str(match.group(2)))


type DurationSeconds = Annotated[
    float,
    BeforeValidator(parse_duration),
    Field(gt=0, allow_inf_nan=False),
]
type ByteSize = Annotated[
    int,
    BeforeValidator(parse_byte_size),
    Field(gt=0),
]
type BindingExpr = Annotated[str, AfterValidator(validate_binding_expr)]

type ScalarValue = str | int | float | bool | None
