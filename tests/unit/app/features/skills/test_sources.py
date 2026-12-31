import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config.loader import load_config
from app.core.config.providers import PROVIDERS
from app.core.config.registry import SectionRegistry
from app.features.agents.config import AGENTS, AgentConfig
from app.features.agents.config import SkillsConfig as AgentSkills
from app.features.agents.entities import TurnScope
from app.features.assets.config import (
    ASSETS,
    AssetsConfig,
    FilesystemAssetSourceConfig,
)
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.services import AssetsService
from app.features.assets.skills import SkillTool, SkillToolSource
from app.providers.contributions import (
    AgentContributions,
    CoreContributions,
    SkillContributions,
)
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.settings import app_with, make_settings


def write_skill(
    root: Path,
    name: str = 'triage',
    content: str = '---\nname: triage\ndescription: Triage issues\n---\nSteps',
) -> Path:
    path = root / name / 'SKILL.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    return path


async def test_filesystem_tool_enabled_allow_and_cached_inventory_without_mcp(
    tmp_path: Path,
) -> None:
    write_skill(tmp_path)
    path = tmp_path / 'config.yaml'
    path.write_text(
        'version: 2\n'
        f'providers: {{test: {{adapter: openai, api_key: test, models: [test]}}}}\nagents: {{scout: {{description: x, instructions: y, use: [test/test], assets: [skills]}}}}\nassets:\n  sources:\n    default:\n      kind: filesystem\n      root: {tmp_path}\n      globs: {{skill: "**/SKILL.md"}}\n',
    )
    # No mcp_servers section is needed even when skills are enabled.
    load_config(path, SectionRegistry((AGENTS, ASSETS, PROVIDERS)))
    app = app_with(make_settings(config_file=path)).build(
        AgentContributions(),
        CoreContributions(),
        SkillContributions(),
    )
    assets = app.resolve(AssetsServiceContract)
    tools = SkillToolSource(
        assets,
        AssetsConfig(
            sources={
                'default': FilesystemAssetSourceConfig(
                    kind='filesystem',
                    root=tmp_path,
                ),
            },
        ),
        logger=make_logger(),
    )
    scope = TurnScope(agent='scout', actor='user:1', channel='test', chat='1')
    agent = AgentConfig(
        description='x',
        instructions='y',
        assets=('skills',),
        skills=AgentSkills(allow=('triage',)),
    )
    harvest = await tools.collect(agent, scope)
    with patch.object(assets, 'inventory', wraps=assets.inventory) as inventory:
        assert await harvest.tools[0][1].invoke('{"name":"triage"}') == 'Steps'
        inventory.assert_awaited_once_with('default', 'skill', {})
    write_skill(
        tmp_path,
        content='---\nname: triage\ndescription: Triage issues\n---\nEdited',
    )
    assert await harvest.tools[0][1].invoke('{"name":"triage"}') == 'Edited'
    unknown = await harvest.tools[0][1].invoke('{"name":"other"}')
    assert isinstance(unknown, str)
    assert 'unknown skill' in unknown
    write_skill(tmp_path, 'later', '---\nname: later\ndescription: Later\n---\nNew')
    assert len(await assets.inventory('default', 'skill', {})) == 1
    disabled = agent.model_copy(update={'assets': ()})
    assert (await tools.collect(disabled, scope)).tools == ()


@pytest.mark.parametrize('refresh', [False, True])
async def test_loading_a_listed_skill_after_its_file_disappears(
    tmp_path: Path,
    refresh: bool,
) -> None:
    path = write_skill(tmp_path / 'skills')
    assets = AssetsService(
        AssetsConfig(
            sources={
                'default': FilesystemAssetSourceConfig(
                    kind='filesystem',
                    root=tmp_path,
                ),
            },
        ),
        None,
        FakeClock(),
        logger=make_logger(),
    )
    inventory = await assets.inventory('default', 'skill', {})
    tool = SkillTool(assets, 'default', inventory, {})
    path.unlink()
    if refresh:
        assets.invalidate()
    assert await tool.invoke('{"name":"triage"}') == (
        "unknown skill 'triage'; available: triage"
    )


async def test_local_inventory_failure_is_not_reported_as_unavailable(
    tmp_path: Path,
) -> None:
    assets = AsyncMock(spec=AssetsServiceContract)
    assets.inventory.side_effect = OSError('local read failure')
    tools = SkillToolSource(
        assets,
        AssetsConfig(
            sources={
                'default': FilesystemAssetSourceConfig(
                    kind='filesystem',
                    root=tmp_path,
                ),
            },
        ),
        logger=make_logger(),
    )
    agent = AgentConfig(
        description='x',
        instructions='y',
        assets=('skills',),
    )
    with pytest.raises(OSError, match='local read failure'):
        await tools.collect(
            agent,
            TurnScope(agent='scout', actor='user:1', channel='test', chat='1'),
        )


async def test_named_filesystem_sources_keep_same_named_skills_separate(
    tmp_path: Path,
) -> None:
    roots = {name: tmp_path / name for name in ('advisor', 'reviewer')}
    for name, root in roots.items():
        write_skill(
            root,
            content=f'---\nname: triage\ndescription: {name}\n---\n{name}',
        )
    path = tmp_path / 'config.yaml'
    path.write_text(
        json.dumps(
            {
                'version': 2,
                'defaults': {'model': 'test/test'},
                'providers': {
                    'test': {
                        'adapter': 'openai',
                        'api_key': 'test',
                        'models': ['test'],
                    },
                },
                'agents': {
                    name: {
                        'description': name,
                        'instructions': 'Help',
                        'assets': ['skills'],
                        'skills': {'source': name},
                    }
                    for name in roots
                },
                'assets': {
                    'sources': {
                        name: {
                            'kind': 'filesystem',
                            'root': str(root),
                            'globs': {'skill': '**/SKILL.md'},
                        }
                        for name, root in roots.items()
                    },
                },
            },
        ),
    )
    app = app_with(make_settings(config_file=path)).build(
        AgentContributions(),
        CoreContributions(),
        SkillContributions(),
    )
    from app.core.config.registry import HuginnConfig

    config = app.resolve(HuginnConfig)
    tools = SkillToolSource(
        app.resolve(AssetsServiceContract),
        config.section(ASSETS),
        logger=make_logger(),
    )
    for name in ('advisor', 'reviewer', 'advisor'):
        harvest = await tools.collect(
            config.section(AGENTS).root[name],
            TurnScope(agent=name, actor='user:1', channel='test', chat='1'),
        )
        assert await harvest.tools[0][1].invoke('{"name":"triage"}') == name
        assert name in harvest.tools[0][1].description
