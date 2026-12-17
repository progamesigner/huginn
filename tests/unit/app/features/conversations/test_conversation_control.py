from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.contracts.runs import ExecutorSelection
from app.core.config.registry import HuginnConfig
from app.features.agents.config import (
    AgentConfig,
    AgentConfigList,
    DefaultsConfig,
)
from app.features.conversations.config import CompactionConfig
from app.features.conversations.services import ConversationControl
from lib.guid import GUIDManager
from lib.llm import ModelRef
from lib.temporal import ClockManager
from tests.helpers.logging import make_logger


@pytest.mark.parametrize(
    ('use', 'default_model'),
    [
        (('p/nested/chat',), None),
        (
            (
                ExecutorSelection(executor='urd/codex/main'),
                'p/nested/chat',
                'other/agent',
            ),
            'other/default',
        ),
        ((ExecutorSelection(executor='urd/codex/main'),), 'p/nested/chat'),
    ],
)
async def test_manual_compaction_uses_first_api_entry_or_defaults(
    monkeypatch: pytest.MonkeyPatch,
    use: tuple[str | ExecutorSelection, ...],
    default_model: str | None,
) -> None:
    repository = AsyncMock()
    repository.latest_agent.return_value = 'scout'
    monkeypatch.setattr(
        'app.features.conversations.services.ConversationRepository',
        MagicMock(return_value=repository),
    )
    compaction = MagicMock()
    compaction.prepare = AsyncMock(return_value=SimpleNamespace(compacted=True))
    monkeypatch.setattr(
        'app.features.conversations.services._compactor',
        MagicMock(return_value=compaction),
    )
    database = MagicMock()
    control = ConversationControl(
        database,
        GUIDManager(),
        ClockManager(),
        MagicMock(),
        HuginnConfig(
            sections={
                'agents': AgentConfigList(
                    {
                        'scout': AgentConfig(
                            description='Scout',
                            instructions='Summarize',
                            use=use,
                        ),
                    },
                ),
                'defaults': DefaultsConfig(model=default_model),
                'compaction': CompactionConfig(),
            },
        ),
        logger=make_logger(),
    )

    assert await control.compact('support', '42') is True
    assert compaction.prepare.await_args is not None
    assert compaction.prepare.await_args.args[1] == ModelRef(
        model='nested/chat',
        provider='p',
    )
