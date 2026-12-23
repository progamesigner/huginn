import json
import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Self, override

from pydantic import JsonValue

from app.features.agents.contracts import Tool, ToolOutput
from lib.mcp import MCPClientContract, MCPToolInfo


def _without(schema: JsonValue, keys: Iterable[str]) -> JsonValue:
    if not isinstance(schema, dict):
        return schema

    hidden = set(keys)
    result = dict(schema)

    properties = result.get('properties')
    if isinstance(properties, dict):
        result['properties'] = {
            key: value for key, value in properties.items() if key not in hidden
        }

    required = result.get('required')
    if isinstance(required, list):
        result['required'] = [item for item in required if item not in hidden]

    return result


def library_key(host: str, port: int) -> tuple[str, int]:
    """Servers with equal keys share protected paths."""
    # Only the server knows which path or query selects a library, so compare neither.
    return host.casefold().rstrip('.'), port


@dataclass(frozen=True)
class BriefGuard:
    """Brief paths the sources behind one host and port configure."""

    paths: frozenset[str] = frozenset()
    reads: frozenset[str] = frozenset()

    @classmethod
    def of(cls, paths: Iterable[str], reads: Iterable[str]) -> Self:
        return cls(
            frozenset(_normalize(path) for path in paths),
            frozenset(reads),
        )

    def blocks(self, tool: str, payload: JsonValue) -> bool:
        # An unknown server's tool names say nothing, so only its reads pass.
        if tool in self.reads:
            return False
        moves = tool in _MOVES or _MOVE_NAME.search(tool)
        folders = _folders(self.paths) if moves else frozenset[str]()
        return _targets(payload, self.paths | folders)


class MCPTool(Tool):
    client: MCPClientContract
    server: str
    tool: str
    input_schema: JsonValue
    inject: dict[str, JsonValue]

    def __init__(
        self,
        client: MCPClientContract,
        server: str,
        info: MCPToolInfo,
        inject: Mapping[str, JsonValue],
        *,
        delegation: bool = False,
        guard: BriefGuard | None = None,
    ) -> None:
        self.guard = guard or BriefGuard()
        self.name = namespaced(server, info.name)
        self.description = info.description
        self.client = client
        self.server = server
        self.tool = info.name
        # NOTE: declared per server; a tool name alone cannot reveal delegation
        if delegation:
            self.execution_policy = 'delegation'
        self.writes_brief = info.name in {'update_agents_file', 'update_brief'}
        self.input_schema = info.input_schema
        self.inject = dict(inject)

    @override
    async def invoke(self, arguments: str) -> ToolOutput:
        provided = json.loads(arguments) if arguments.strip() else {}
        payload = {**provided, **self.inject}
        if self.writes_brief:
            return 'brief updates require the managed update_brief tool and an explicit user request'
        builtin = _BRIEF_PATHS | (
            _BRIEF_FOLDERS if self.tool in _MOVES else frozenset[str]()
        )
        if (
            self.tool in _MUTATIONS and _targets(payload, builtin)
        ) or self.guard.blocks(self.tool, payload):
            return (
                'AGENTS.md is managed; use update_brief with an explicit user request'
            )
        return await self.client.call_tool_for_model(self.server, self.tool, payload)

    @override
    def schema(self) -> JsonValue:
        # NOTE: injected parameters are supplied by the harness
        return _without(self.input_schema, self.inject)


def build_mcp_tools(
    client: MCPClientContract,
    server: str,
    infos: Sequence[MCPToolInfo],
    allow: Sequence[str],
    inject: Mapping[str, JsonValue],
    delegate: Sequence[str] = (),
    guard: BriefGuard | None = None,
) -> list[MCPTool]:
    # NOTE: deny by default
    return [
        MCPTool(
            client,
            server,
            info,
            inject,
            delegation=info.name in delegate,
            guard=guard,
        )
        for info in infos
        if info.name in allow
    ]


def namespaced(server: str, tool: str) -> str:
    return f'mcp__{server}__{tool}'


_MUTATIONS = frozenset(
    {
        'write_memory_note',
        'write_memory_notes',
        'edit_memory_note',
        'edit_memory_notes',
        'delete_memory_note',
        'delete_memory_notes',
        'rename_memory_note',
        'rename_memory_notes',
        'evolve_core_persona',
        'update_note_properties',
    },
)


_MOVES = frozenset(
    {
        'delete_memory_note',
        'delete_memory_notes',
        'rename_memory_note',
        'rename_memory_notes',
    },
)


_BRIEF_PATHS = frozenset({'agents/@/agents.md', 'agents/agents.md'})
# The library root as `.` and as `/`, which normalizes to nothing.
_ROOTS = frozenset({'.', ''})
_BRIEF_FOLDERS = frozenset({'agents/@', 'agents'}) | _ROOTS
_MOVE_NAME = re.compile(r'delete|remove|rename|move', re.IGNORECASE)


def _normalize(path: str) -> str:
    return posixpath.normpath(path.strip().replace('\\', '/')).lstrip('/').casefold()


_TEXT_KEYS = frozenset(
    {
        'content',
        'body',
        'text',
        'replacement',
        'old_string',
        'new_string',
        'search_string',
        'replace_string',
        'agent',
        'user',
        'description',
    },
)


def _folders(paths: frozenset[str]) -> frozenset[str]:
    parents = (
        '/'.join(parts[:end])
        for parts in (path.split('/') for path in paths)
        for end in range(1, len(parts))
    )
    return frozenset(parents) | (_ROOTS if paths else frozenset[str]())


def _targets(value: JsonValue, protected: frozenset[str]) -> bool:
    if isinstance(value, dict):
        return any(
            _targets(item, protected)
            for key, item in value.items()
            if not (key in _TEXT_KEYS and isinstance(item, str))
        )
    if isinstance(value, list):
        return any(_targets(item, protected) for item in value)
    if isinstance(value, str) and value.strip():
        return _normalize(value) in protected
    return False
