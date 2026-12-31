import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.contracts.runs import RunOrigin
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, AgentConfig
from app.features.agents.entities import TurnScope
from app.features.assets.config import ASSETS, MCPAssetSourceConfig
from app.features.mcp.config import MCP_SERVERS
from app.features.mcp.sources import MCPToolSource
from app.features.mcp.worker import WorkerTools
from app.providers import HuginnProvider
from lib.mcp import MCPToolInfo
from tests.helpers.logging import make_logger
from tests.helpers.muninn import SOURCE as MUNINN
from tests.helpers.settings import app_with, make_settings
from tests.unit.app.features.mcp.test_sources import FakeClient

_BASE = {
    'providers': {'openai': {'adapter': 'openai', 'api_key': 'test'}},
    'defaults': {'model': 'openai/gpt-5-mini'},
    'mcp_servers': {
        'memory': {
            'transport': 'http',
            'url': 'https://memory.test',
            'inject': {'agent': 'default', 'region': 'tw'},
            'bind': {'user': 'handle', 'owner': 'actor'},
        },
    },
}


def _load(
    tmp_path: Path,
    agent: dict[str, object],
    *,
    source: dict[str, object] | None = None,
) -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(
        json.dumps(
            {
                'version': 2,
                **_BASE,
                'assets': {
                    'sources': {
                        'default': {
                            **MUNINN,
                            **(source or {}),
                        },
                    },
                },
                'agents': {
                    'scout': {'description': 'Scout', 'instructions': 'Help', **agent},
                },
            },
        ),
    )
    return (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(HuginnConfig)
    )


def test_tool_strings_and_objects_can_be_mixed(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        {
            'tools': [
                'read_document',
                'fetch',
                {'name': 'react', 'params': {'emoji': '👍'}},
            ],
        },
    )
    tools = config.section(AGENTS).root['scout'].tools
    assert [tool.name for tool in tools] == ['read_document', 'fetch', 'react']
    assert tools[2].params == {'emoji': '👍'}


@pytest.mark.parametrize(
    'reference',
    [['recall'], {'allow': ['recall'], 'delegate': ['recall']}],
)
def test_mcp_mapping_accepts_shorthand_and_object(
    tmp_path: Path,
    reference: object,
) -> None:
    config = _load(tmp_path, {'mcp': {'memory': reference}})
    ref = config.section(AGENTS).root['scout'].mcp['memory']
    assert ref.allow == ('recall',)
    assert ref.inject == {'agent': 'default', 'region': 'tw'}
    assert ref.bind == {'user': 'handle', 'owner': 'actor'}
    assert ref.delegate == (('recall',) if isinstance(reference, dict) else ())


def test_mcp_agent_overrides_each_default_key(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        {
            'mcp': {
                'memory': {
                    'inject': {'agent': 'advisor', 'extra': 1},
                    'bind': {'user': 'account'},
                },
            },
        },
    )
    ref = config.section(AGENTS).root['scout'].mcp['memory']
    assert ref.inject == {'agent': 'advisor', 'region': 'tw', 'extra': 1}
    assert ref.bind == {'user': 'account', 'owner': 'actor'}
    server = config.section(MCP_SERVERS).root['memory']
    assert server.inject['agent'] == 'default'
    assert server.bind['user'] == 'handle'


@pytest.mark.parametrize(
    'overlay',
    [{'inject': {'user': 'fixed'}}, {'bind': {'agent': 'agent'}}],
)
def test_merged_mcp_injection_rejects_cross_source_overlap(
    tmp_path: Path,
    overlay: object,
) -> None:
    with pytest.raises(
        ConfigError,
        match=r'agents.scout.mcp.memory: .*inject and bind overlap',
    ):
        _load(tmp_path, {'mcp': {'memory': overlay}})


def test_asset_source_inherits_and_overrides_server_defaults(tmp_path: Path) -> None:
    config = _load(tmp_path, {'assets': ['skills', 'commands', 'subagents', 'brief']})
    assets = config.section(ASSETS)
    source = assets.sources['default']
    assert isinstance(source, MCPAssetSourceConfig)
    assert source.inject == {'agent': 'default', 'region': 'tw'}
    assert source.bind == {'user': 'handle', 'owner': 'actor'}
    scope = TurnScope(
        actor='user:1',
        handle='alice',
        agent='scout',
        channel='test',
        chat='1',
    )
    assert assets.binding('default', scope) == {
        'agent': 'default',
        'region': 'tw',
        'user': 'alice',
        'owner': 'user:1',
    }


@pytest.mark.parametrize('setting', ['skills', 'commands', 'subagents', 'brief'])
def test_assets_list_enables_each_kind(tmp_path: Path, setting: str) -> None:
    config = _load(tmp_path, {'assets': [setting]})
    agent = config.section(AGENTS).root['scout']
    assert agent.assets == (setting,)
    assert 'enabled' not in getattr(agent, setting).model_dump()


@pytest.mark.parametrize('assets', [['skills', 'skills'], ['unknown']])
def test_assets_list_rejects_duplicates_and_unknown_kinds(
    tmp_path: Path,
    assets: list[str],
) -> None:
    with pytest.raises(ValidationError, match='assets'):
        _load(tmp_path, {'assets': assets})


def test_brief_writes_require_brief_in_assets(tmp_path: Path) -> None:
    with pytest.raises(
        ValidationError,
        match=r'brief\.writable requires brief in assets',
    ):
        _load(tmp_path, {'brief': {'writable': True}})
    assert (
        _load(tmp_path, {'assets': ['brief'], 'brief': {'writable': True}})
        .section(AGENTS)
        .root['scout']
        .brief.writable
    )


@pytest.mark.parametrize('setting', ['skills', 'commands', 'subagents', 'brief'])
def test_removed_enabled_keys_explain_the_assets_list(
    tmp_path: Path,
    setting: str,
) -> None:
    with pytest.raises(
        ConfigError,
        match=rf'agents.scout.{setting}.enabled: removed; .*assets',
    ):
        _load(tmp_path, {setting: {'enabled': True}})


def test_old_mcp_list_explains_the_mapping_form(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'agents.scout.mcp: .*removed; .*memory:'):
        _load(tmp_path, {'mcp': [{'server': 'memory', 'allow': ['recall']}]})


async def test_local_and_worker_tools_use_merged_server_bindings(
    tmp_path: Path,
) -> None:
    config = _load(tmp_path, {'mcp': {'memory': ['recall']}})
    client = FakeClient(
        {
            'memory': (
                MCPToolInfo(
                    name='recall',
                    description='Recall',
                    input_schema={
                        'type': 'object',
                        'properties': {
                            name: {'type': 'string'}
                            for name in ('query', 'agent', 'user', 'owner', 'region')
                        },
                    },
                ),
            ),
        },
    )
    source = MCPToolSource(client, logger=make_logger())
    scope = TurnScope(
        actor='user:1',
        handle='alice',
        agent='scout',
        channel='test',
        chat='1',
    )
    harvest = await source.collect(config.section(AGENTS).root['scout'], scope)
    await harvest.tools[0][1].invoke('{"query":"plans"}')
    worker = WorkerTools(lambda: (source,), lambda: config)
    origin = RunOrigin(
        agent='scout',
        actor='user:1',
        handle='alice',
        channel='test',
        chat='1',
    )
    assert [tool.name for tool in await worker.list(origin)] == ['recall']
    await worker.call(origin, 'recall', {'query': 'plans'})
    expected = (
        'memory',
        'recall',
        {
            'query': 'plans',
            'agent': 'default',
            'region': 'tw',
            'user': 'alice',
            'owner': 'user:1',
        },
    )
    assert client.calls == [expected, expected]


def test_direct_agent_config_accepts_short_mcp_references() -> None:
    agent = AgentConfig.model_validate_json(
        '{"description":"Scout","mcp":{"memory":["recall"]}}',
    )
    assert agent.mcp['memory'].allow == ('recall',)


def test_direct_agent_config_accepts_string_tools_and_exposes_them_in_schema() -> None:
    agent = AgentConfig.model_validate_json(
        '{"description":"Scout","tools":["fetch",{"name":"react"}]}',
    )
    assert [tool.name for tool in agent.tools] == ['fetch', 'react']
    schema = AgentConfig.model_json_schema()
    assert {'type': 'string'} in schema['$defs']['ToolRefValue']['anyOf']


def test_old_server_key_explains_mapping_keys(tmp_path: Path) -> None:
    with pytest.raises(
        ConfigError,
        match=r'agents.scout.mcp.memory.server: removed; .*memory:',
    ):
        _load(tmp_path, {'mcp': {'memory': {'server': 'memory'}}})


def test_asset_source_overlays_each_server_default_key(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        {},
        source={'inject': {'agent': 'advisor'}, 'bind': {'user': 'account'}},
    )
    source = config.section(ASSETS).sources['default']
    assert isinstance(source, MCPAssetSourceConfig)
    assert source.inject == {'agent': 'advisor', 'region': 'tw'}
    assert source.bind == {'user': 'account', 'owner': 'actor'}


@pytest.mark.parametrize(
    'source',
    [{'inject': {'user': 'fixed'}}, {'bind': {'agent': 'agent'}}],
)
def test_merged_asset_injection_rejects_cross_source_overlap(
    tmp_path: Path,
    source: dict[str, object],
) -> None:
    with pytest.raises(
        ConfigError,
        match=r'assets.sources.default: .*inject and bind overlap',
    ):
        _load(tmp_path, {}, source=source)
