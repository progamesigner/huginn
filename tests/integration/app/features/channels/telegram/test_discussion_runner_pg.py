from typing import override

import pytest

from app.contracts.runs import ExecutorSelection
from app.core.config.registry import HuginnConfig, SectionRegistry
from app.features.agents.config import AGENTS, GroupCapabilities
from lib.llm import FinishChunk

from .test_crash_recovery_pg import _EXECUTOR, Model, eventually, says
from .test_shared_pg import Trio, broadcast

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Board(Trio):
    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        config = super().config(sections)
        agents = config.section(AGENTS).root
        agents['editor'] = agents['editor'].model_copy(
            update={
                'group': GroupCapabilities(
                    runner=ExecutorSelection(executor=_EXECUTOR),
                ),
            },
        )
        return config


async def test_runner_answers_once_after_seeing_other_bots(
    database_url: str,
    redis_url: str,
) -> None:
    bot = Board(database_url, redis_url, chat=-4321)
    model = Model(
        *[(*says(text), FinishChunk(reason='stop')) for text in ('one', 'two')],
    )
    async with bot.running(model) as process:
        await broadcast(process, 11, '@all topic')
        result = await process.client.post(
            '/v1/attempts',
            headers={'Authorization': 'Bearer runner-key'},
            json={'executors': [_EXECUTOR], 'wait': 10},
        )
        assert result.status_code == 201
        await bot.heard(2)
        assert [text for text, _ in bot.sent] == ['one', 'two']
        claim = result.json()
        payload = claim['run']['payload']
        assert 'topic' in payload['prompt']
        assert 'one' in payload['prompt']
        assert 'two' in payload['prompt']
        assert 'Edit.' in payload['instructions']
        assert 'discussion' not in claim['run']['origin_scope']
        response = await process.client.put(
            f'/v1/attempts/{claim["attempt"]["id"]}/result',
            headers={'Authorization': f'Bearer {claim["token"]}'},
            json={'status': 'succeeded', 'output': {'text': 'three'}},
        )
        assert response.is_success
        await bot.heard(3)
        await eventually(process.settled)
        assert [text for text, _ in bot.sent] == ['one', 'two', 'three']
