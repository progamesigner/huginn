from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.agents.config import AgentConfigList
from app.features.conversations.config import CompactionConfig
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, EventTarget
from tests.unit.app.features.agents.test_group_turn import discussion

from .test_event_http_pg import answer_next, http_service, principal

pytestmark = pytest.mark.integration


async def test_http_members_read_one_ordered_discussion_after_replay(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    handler, model = discussion(['proposal', 'review', 'conclusion'])
    handler.store = service.transcript
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(handler.router.agents))
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(principal('alice').client, agents=frozenset(handler.router.agents))
    member = replace(owner, asserted_user='bob')
    group = service.history(session, owner)
    created = await group.create_group()
    await group.set_member(created.id, 'bob', present=True)
    body = CreateEvent(
        target=EventTarget(channel='http-group', chat=str(created.id)),
        text='Make a plan',
        agent='scout',
        respond=True,
        discuss=True,
    )
    receipt, _ = await service.create(body, EventPrincipal(member), 'first')
    assert await answer_next(service, session)
    replay, duplicate = await service.create(body, EventPrincipal(member), 'first')
    assert duplicate
    assert replay.event.id == receipt.event.id
    assert len(model.requests) == 3
    first = await group.events(created.id, 10)
    other = await service.history(session, member).events(created.id, 10)
    assert first == other
    assert [event.content['text'] for event in first.data] == [
        'Make a plan',
        'proposal',
        'review',
        'conclusion',
    ]
    assert [event.author_name for event in first.data[1:]] == [
        'scout',
        'editor',
        'scout',
    ]
