from unittest.mock import AsyncMock

from app.features.agents.config import AgentConfig
from app.features.agents.entities import TurnInput, TurnPrompt, TurnScope
from app.features.agents.services import AgentRunner, build_tool_set
from app.features.assets.config import AssetsConfig, MCPAssetSourceConfig
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.entities import Asset, AssetMeta
from app.features.assets.skills import SkillToolSource
from lib.llm import (
    FinishChunk,
    ModelCapabilities,
    TextChunk,
    ToolCallChunk,
    ToolResultSegment,
)
from lib.temporal import ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.features.agents.test_agent_runner import FakeLLM


async def test_agent_loads_a_skill_through_the_tool_loop() -> None:
    assets = AsyncMock(spec=AssetsServiceContract)
    meta = AssetMeta(
        kind='skill',
        source='default',
        name='triage',
        path='s/triage.md',
        frontmatter={},
    )
    assets.inventory.return_value = (meta,)
    assets.load.return_value = Asset(meta=meta, body='# Triage\n\n1. Stay calm.')
    agent = AgentConfig(
        description='x',
        instructions='y',
        assets=('skills',),
    )
    tools, _ = await build_tool_set(
        (
            SkillToolSource(
                assets,
                AssetsConfig(
                    sources={'default': MCPAssetSourceConfig(server='memory')},
                ),
                logger=make_logger(),
            ),
        ),
        agent,
        TurnScope(actor='user:1', agent='test', channel='test', chat='1'),
        logger=make_logger(),
    )
    assert "<skill name='triage'>triage</skill>" in tools.tools['skill'].description
    llm = FakeLLM(
        [
            [
                ToolCallChunk(
                    index=0,
                    id='c1',
                    name='skill',
                    arguments='{"name": "triage"}',
                ),
                FinishChunk(reason='tool_calls'),
            ],
            [TextChunk(text='done'), FinishChunk(reason='stop')],
        ],
    )
    runner = AgentRunner(llm, tools, ClockManager(), logger=make_logger())

    output = await runner.run(
        TurnInput(
            instructions='be helpful',
            prompts=(TurnPrompt(text='help', actor='user:1'),),
            model='test-model',
            now=FakeClock().now(),
            channel='support_bot',
            capabilities=ModelCapabilities(),
        ),
        RecordingReply(),
    )

    result = llm.requests[1].messages[-1].segments[0]
    assert output.text == 'done'
    assert output.steps[0].tools[0].name == 'skill'
    assert isinstance(result, ToolResultSegment)
    assert 'Stay calm.' in result.content
