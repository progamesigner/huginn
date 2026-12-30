from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import DelegatedTurn
from app.core.exceptions import ForbiddenAgentError
from app.features.agents.config import AgentConfigList, GroupCapabilities
from app.features.conversations.config import CompactionConfig
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from tests.unit.app.features.agents.test_group_turn import discussion

from .test_event_http_pg import http_service, principal

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('changed', [False, True])
async def test_runner_approval_and_metadata_survive_the_queue(
    session: AsyncSession,
    changed: bool,
) -> None:
    service = http_service(session)
    handler, model = discussion(['first', 'summary'])
    executor = 'shared/test/public'
    agents = dict(handler.router.agents)
    handler.router.agents = agents
    agents['editor'] = agents['editor'].model_copy(
        update={
            'group': GroupCapabilities.model_validate(
                {'runner': {'executor': executor}},
            ),
        },
    )
    handler.store = service.transcript
    handler.runs = LocalRuns(service.database, service.guid, service.clock)
    delegate = AsyncMock()
    handler.delegate = delegate
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(agents))
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(principal('alice').client, agents=frozenset(agents))
    group = service.history(session, owner)
    created = await group.create_group()
    body = CreateEvent.model_validate(
        {
            'target': {'channel': 'http-group', 'chat': str(created.id)},
            'text': 'Discuss',
            'agent': 'scout',
            'respond': True,
            'discuss': True,
        },
    )
    with pytest.raises(ForbiddenAgentError):
        await service.create(body, EventPrincipal(owner), None)
    assert not (await group.events(created.id, 10)).data
    approved = replace(owner, run_executors=frozenset({executor}))
    await service.create(body, EventPrincipal(approved), None)
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert turn is not None
    if changed:
        agents['editor'] = agents['editor'].model_copy(
            update={'group': GroupCapabilities()},
        )
        service.config.sections['agents'] = AgentConfigList(dict(agents))
        with pytest.raises(ForbiddenAgentError):
            await service.answer(turn)
        assert not model.requests
        delegate.run.assert_not_awaited()
        return

    delegate.run.return_value = DelegatedTurn(
        text='review',
        executor=executor,
        model='actual',
    )
    await service.answer(turn)
    delegate.run.assert_awaited_once()
    row = await session.get(AgentRunRecord, turn.claim.run, populate_existing=True)
    assert row is not None
    assert row.max_attempts == row.attempt_count
    event = await session.scalar(
        select(EventRecord).where(
            EventRecord.agent_run_id == turn.claim.run,
            EventRecord.agent == 'editor',
        ),
    )
    assert event is not None
    assert isinstance(event.body, dict)
    assert event.body['answering'] == {
        'model': 'actual',
        'executor': executor,
        'provider': None,
    }
    assert [e.content['text'] for e in (await group.events(created.id, 10)).data] == [
        'Discuss',
        'first',
        'review',
        'summary',
    ]
