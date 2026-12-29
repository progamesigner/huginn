from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.agents.config import AgentConfigList
from app.features.conversations.config import CompactionConfig
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, EventTarget
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from tests.unit.app.features.agents.test_group_turn import discussion

from .test_event_http_pg import http_service, principal

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ('options', 'authors'),
    [
        ({'agent': 'scout'}, ['scout']),
        (
            {'agent': 'scout', 'discuss': True, 'rounds': 2},
            ['scout', 'editor', 'observer'] * 2 + ['scout'],
        ),
        (
            {'agent': 'scout', 'discuss': True, 'participants': ['scout', 'observer']},
            ['scout', 'observer', 'scout'],
        ),
        ({'reply_all': True}, ['editor', 'observer', 'scout']),
        ({'reply_all': True, 'agent': 'observer'}, ['observer', 'editor', 'scout']),
    ],
)
async def test_http_members_read_one_ordered_discussion_after_replay(
    session: AsyncSession,
    options: dict[str, object],
    authors: list[str],
) -> None:
    service = http_service(session)
    answers = [f'answer-{index}' for index in range(len(authors))]
    handler, model = discussion(answers)
    handler.router.agents = {
        **handler.router.agents,
        'observer': handler.router.agents['scout'],
    }
    handler.store = service.transcript
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(handler.router.agents))
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(
        principal('alice').client,
        agent=None,
        agents=frozenset(handler.router.agents),
    )
    member = replace(owner, asserted_user='bob')
    group = service.history(session, owner)
    created = await group.create_group()
    await group.set_member(created.id, 'bob', present=True)
    body = CreateEvent.model_validate(
        {
            'target': EventTarget(channel='http-group', chat=str(created.id)),
            'text': 'Make a plan',
            'respond': True,
            **options,
        },
    )
    receipt, _ = await service.create(body, EventPrincipal(member), 'first')
    assert receipt.run is not None
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert turn is not None
    await service.answer(turn)
    await queue.hand_over(turn, service.clock.now())
    recovered = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert recovered is not None
    assert recovered.saved == answers[-1]
    await queue.end(recovered, None, service.clock.now())
    run = await session.get(AgentRunRecord, receipt.run.id, populate_existing=True)
    assert run is not None
    assert run.status == 'succeeded'
    replay, duplicate = await service.create(body, EventPrincipal(member), 'first')
    assert duplicate
    assert replay.event.id == receipt.event.id
    assert len(model.requests) == len(authors)
    first = await group.events(created.id, 10)
    other = await service.history(session, member).events(created.id, 10)
    assert first == other
    assert [event.content['text'] for event in first.data] == [
        'Make a plan',
        *answers,
    ]
    assert [event.author_name for event in first.data[1:]] == authors
