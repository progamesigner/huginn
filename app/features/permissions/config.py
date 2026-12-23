import unicodedata
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

from app.core.config.registry import SectionSpec
from app.core.config.schema import ConfigValue

# NOTE: bounds keep a document from stalling the event loop that reads it
MAX_RULES = 100
MAX_PATTERN = 200


def _printable(value: str) -> str:
    if any(unicodedata.category(char).startswith('C') for char in value):
        raise ValueError('control and unassigned characters are not allowed')
    return value


type ToolPattern = Annotated[
    str,
    Field(min_length=1, max_length=MAX_PATTERN),
    AfterValidator(_printable),
]


class PermissionRule(ConfigValue):
    tool: ToolPattern
    action: Annotated[Literal['allow', 'ask', 'deny'], Field()]


class PermissionsConfig(ConfigValue):
    rules: Annotated[tuple[PermissionRule, ...], Field(max_length=MAX_RULES)] = ()
    # NOTE: all that may run while a permission document cannot be read
    safe: Annotated[tuple[str, ...], Field()] = ()


PERMISSIONS = SectionSpec('permissions', PermissionsConfig)
