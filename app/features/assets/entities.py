from typing import Annotated, Literal

from pydantic import Field, JsonValue

from app.core.schema import AppValue

type AssetKind = Literal['skill', 'command', 'subagent', 'workflow']


class AssetMeta(AppValue):
    kind: Annotated[AssetKind, Field()]
    name: Annotated[str, Field()]
    path: Annotated[str, Field()]
    source: Annotated[str, Field()]
    frontmatter: Annotated[dict[str, JsonValue], Field()]


class Asset(AppValue):
    meta: Annotated[AssetMeta, Field()]
    body: Annotated[str, Field()]


class AssetDocument(AppValue):
    content: Annotated[str, Field()]
    version: Annotated[str | None, Field()] = None


type ConfigName = Literal['permissions', 'hooks', 'mcp']


class ConfigAbsent(AppValue):
    """No document applies: none is stored, configured or allowed for this source."""


class ConfigValid(AppValue):
    value: Annotated[dict[str, JsonValue], Field()]
    version: Annotated[str, Field()]


class ConfigLastValid(AppValue):
    """The current document cannot be used, so this is the one read before it."""

    value: Annotated[dict[str, JsonValue], Field()]
    version: Annotated[str, Field()]
    reason: Annotated[Literal['invalid', 'unreadable'], Field()]
    # NOTE: the version of the file that is there but cannot be used, to replace it
    current: Annotated[str | None, Field()] = None


class ConfigUnavailable(AppValue):
    reason: Annotated[Literal['invalid', 'unreadable'], Field()]
    current: Annotated[str | None, Field()] = None


type ConfigDocument = ConfigAbsent | ConfigValid | ConfigLastValid | ConfigUnavailable
