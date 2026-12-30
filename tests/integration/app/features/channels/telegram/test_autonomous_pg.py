from typing import override
from unittest.mock import patch

import pytest

from app.core.config.registry import HuginnConfig, SectionRegistry
from lib.llm import FinishChunk

from . import test_crash_recovery_pg as recovery
from .test_crash_recovery_pg import Model, eventually, says
from .test_shared_pg import Trio, broadcast

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Autonomous(Trio):
    dynamic = True
    rounds = 4

    @override
    def config(self, sections: SectionRegistry) -> HuginnConfig:
        config = recovery._CONFIG.replace(
            'defaults: {{model: openai/gpt-5-mini}}',
            'defaults: {{model: openai/gpt-5-mini, discussion: {{autonomous: true}}}}',
        )
        with patch.object(recovery, '_CONFIG', config):
            return super().config(sections)


async def test_unanimous_group_stops_after_handoff_and_delivers_only_public_text(
    database_url: str, redis_url: str,
) -> None:
    bot = Autonomous(database_url, redis_url, chat=-67548)
    responses = ['[[next:3]]\nplan', 'change', '[[agree]]', '[[agree]]', 'final']
    model = Model(*[(*says(text), FinishChunk(reason='stop')) for text in responses])
    async with bot.running(model) as process:
        for number, name in enumerate(('ScoutBot', 'AskBot', 'EditBot'), 11):
            await broadcast(process, number, f'/join@{name}')
        await broadcast(process, 14, '@OtherBot question')
        await broadcast(process, 15, 'discuss')
        await bot.heard(3)
        await eventually(process.settled)
        await broadcast(process, 15, 'discuss')
        assert len(model.requests) == 5
        assert [text for text, _ in bot.sent] == ['plan', 'change', 'final']
        assert bot.senders == [
            '/botbot-token/sendMessage', '/botthird-token/sendMessage', '/botbot-token/sendMessage',
        ]
        assert len(await process.runs()) == 1
