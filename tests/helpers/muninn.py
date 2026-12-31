"""An operator's `kind: mcp` source for Muninn, with everything spelled out."""

from pydantic import JsonValue

from app.features.assets.config import MCPAssetSourceConfig

GLOBS = dict[str, JsonValue](
    {
        'skill': 'Agents/@/skills/**/SKILL.md',
        'command': 'Agents/@/commands/*.md',
        'subagent': 'Agents/@/agents/*/PROMPT.md',
    },
)
SOURCE = dict[str, JsonValue](
    {
        'kind': 'mcp',
        'server': 'memory',
        'list_tool': 'list_memory_notes',
        'read_tool': 'read_memory_note',
        'globs': GLOBS,
        'brief_path': 'Agents/@/AGENTS.md',
    },
)


def muninn_source(**overrides: JsonValue) -> MCPAssetSourceConfig:
    return MCPAssetSourceConfig.model_validate({**SOURCE, **overrides})
