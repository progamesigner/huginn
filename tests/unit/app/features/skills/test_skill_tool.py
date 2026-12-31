from unittest.mock import AsyncMock

import pytest

from app.features.agents.config import AgentConfig, SkillsConfig
from app.features.agents.entities import TurnScope
from app.features.agents.tooling import ToolSet
from app.features.assets.config import AssetsConfig, MCPAssetSourceConfig
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.entities import Asset, AssetMeta
from app.features.assets.skills import SkillParams, SkillTool, SkillToolSource
from lib.llm import ToolCallSegment
from tests.helpers.logging import make_logger


def _meta(name: str) -> AssetMeta:
    return AssetMeta(
        name=name,
        kind='skill',
        source='default',
        frontmatter={'description': f'{name} does things'},
        path=f's/{name}.md',
    )


def _assets(*names: str) -> AsyncMock:
    assets = AsyncMock(spec=AssetsServiceContract)
    assets.inventory.return_value = tuple(_meta(name) for name in names)
    return assets


def build(*names: str) -> tuple[ToolSet, AsyncMock]:
    assets = _assets(*names)
    tools = ToolSet(logger=make_logger())
    tools.add('skill', SkillTool(assets, 'default', assets.inventory.return_value, {}))
    return tools, assets


def test_description_embeds_the_inventory() -> None:
    tools, _ = build('alpha', 'beta')

    description = tools.tools['skill'].description

    assert "<skill name='alpha'>alpha does things</skill>" in description
    assert "<skill name='beta'>" in description


def test_schema_exposes_only_name() -> None:
    schema = SkillParams.model_json_schema()

    assert set(schema['properties']) == {'name'}


async def test_loading_a_skill_returns_its_body() -> None:
    tools, assets = build('alpha')
    assets.load.return_value = Asset(meta=_meta('alpha'), body='do the thing')

    result, _ = await tools.execute(
        ToolCallSegment(id='c1', name='skill', arguments='{"name": "alpha"}'),
    )

    assert not result.error
    assert 'do the thing' in result.content


def _source(*names: str) -> SkillToolSource:
    return SkillToolSource(
        _assets(*names),
        AssetsConfig(sources={'default': MCPAssetSourceConfig(server='memory')}),
        logger=make_logger(),
    )


def _agent(*, enabled: bool = True, allow: tuple[str, ...] = ()) -> AgentConfig:
    return AgentConfig(
        description='x',
        instructions='y',
        assets=('skills',) if enabled else (),
        skills=SkillsConfig(allow=allow),
    )


_SCOPE = TurnScope(actor='user:1', agent='test', channel='test', chat='1')


async def test_source_narrows_the_inventory_to_the_allowlist() -> None:
    harvest = await _source('triage', 'report').collect(
        _agent(allow=('triage',)),
        _SCOPE,
    )

    assert 'triage' in harvest.tools[0][1].description
    assert 'report' not in harvest.tools[0][1].description
    assert await harvest.tools[0][1].invoke('{"name":"report"}') == (
        "unknown skill 'report'; available: triage"
    )


async def test_source_offers_everything_when_the_allowlist_is_empty() -> None:
    harvest = await _source('triage', 'report').collect(_agent(), _SCOPE)

    assert 'triage' in harvest.tools[0][1].description
    assert 'report' in harvest.tools[0][1].description


async def test_source_names_the_tool_so_agents_need_not_hardcode_it() -> None:
    harvest = await _source('triage').collect(_agent(), _SCOPE)

    assert [name for name, _ in harvest.tools] == ['skill']


async def test_source_contributes_nothing_when_the_agent_disables_skills() -> None:
    harvest = await _source('triage').collect(_agent(enabled=False), _SCOPE)

    assert harvest.tools == ()
    assert harvest.unreachable == ()


async def test_source_withholds_skills_when_a_bound_scope_is_missing() -> None:
    assets = _assets('triage')
    tools = SkillToolSource(
        assets,
        AssetsConfig(
            sources={
                'default': MCPAssetSourceConfig(
                    server='memory',
                    bind={'user': 'handle'},
                ),
            },
        ),
        logger=make_logger(),
    )

    harvest = await tools.collect(_agent(), _SCOPE)

    assert harvest.tools == ()


async def test_source_carries_bound_scope_from_inventory_into_load() -> None:
    assets = _assets('triage')
    tools = SkillToolSource(
        assets,
        AssetsConfig(
            sources={
                'default': MCPAssetSourceConfig(
                    server='memory',
                    inject={'agent': 'default'},
                    bind={'user': 'handle'},
                ),
            },
        ),
        logger=make_logger(),
    )
    assets.load.return_value = Asset(meta=_meta('triage'), body='do the thing')
    scope = TurnScope(
        actor='user:1',
        agent='test',
        channel='test',
        chat='1',
        handle='alice',
    )

    harvest = await tools.collect(_agent(), scope)
    result = await harvest.tools[0][1].invoke('{"name":"triage"}')

    assert isinstance(result, str)
    assert 'do the thing' in result
    expected = {'agent': 'default', 'user': 'alice'}
    assets.inventory.assert_awaited_once_with('default', 'skill', expected)
    assets.load.assert_awaited_once_with('default', 'skill', 'triage', expected)


# NOTE: the inventory is read off a remote server, so this is a thing that happens --
# raising took the whole turn down over a library the agent could have answered without
async def test_a_source_that_cannot_read_the_inventory_offers_no_skills(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assets = _assets()
    assets.inventory.side_effect = RuntimeError('memory: not connected')
    source = SkillToolSource(
        assets,
        AssetsConfig(sources={'default': MCPAssetSourceConfig(server='memory')}),
        logger=make_logger(),
    )

    with caplog.at_level('ERROR'):
        harvest = await source.collect(_agent(), _SCOPE)

    assert harvest.tools == ()
    assert harvest.unreachable == ('skills',)
    assert any('skill inventory' in message for message in caplog.messages)


async def test_unknown_skill_lists_the_available_ones() -> None:
    tools, assets = build('alpha', 'beta')

    result, _ = await tools.execute(
        ToolCallSegment(id='c1', name='skill', arguments='{"name": "gamma"}'),
    )

    assert "unknown skill 'gamma'" in result.content
    assert 'alpha, beta' in result.content
    assets.load.assert_not_awaited()
