from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue


@dataclass(frozen=True)
class MCPServer:
    name: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    path_prefix: str = '/'


@dataclass(frozen=True)
class MCPToolInfo:
    name: str
    description: str
    input_schema: JsonValue

    agent: str | None = None
    scope: str | None = None
    server_url: str | None = None
    server: str | None = None
    definition_digest: str | None = None
    schema_digest: str | None = None

    @property
    def identity(self) -> tuple[str, str] | None:
        return None if self.server is None else (self.server, self.name)
