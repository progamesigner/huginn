import hashlib
import json
import re
from dataclasses import replace

from pydantic import JsonValue

from .dynamic import DynamicDefinition, HostPolicy
from .types import MCPToolInfo


def _bounded_schema(value: JsonValue, rules: HostPolicy) -> bool:
    remaining = rules.max_schema_bytes
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > rules.max_schema_depth:
            return False
        remaining -= 1
        if isinstance(item, dict):
            if len(item) > remaining:
                return False
            for key, child in item.items():
                remaining -= len(key.encode()) + 4
                pending.append((child, depth + 1))
        elif isinstance(item, list):
            if len(item) > remaining:
                return False
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            remaining -= len(item.encode())
        if remaining < 0:
            return False
    return len(json.dumps(value, ensure_ascii=True).encode()) <= rules.max_schema_bytes


def bounded_tool(
    info: MCPToolInfo,
    definition: DynamicDefinition,
    rules: HostPolicy,
) -> MCPToolInfo | None:
    if (
        not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', info.name)
        or len(info.description) > rules.max_description
        or any(ord(char) < 32 and char not in '\n\t' for char in info.description)
        or not _bounded_schema(info.input_schema, rules)
    ):
        return None
    digest = hashlib.sha256(
        json.dumps(
            [info.name, info.description, info.input_schema],
            sort_keys=True,
            separators=(',', ':'),
        ).encode(),
    ).hexdigest()
    return replace(
        info,
        description=f'[Third-party MCP content]\n{info.description}',
        server=definition.name,
        definition_digest=definition.digest,
        schema_digest=digest,
    )
