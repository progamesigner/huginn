from collections.abc import AsyncIterator
from dataclasses import replace
from unittest.mock import patch

import pytest
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import STOPPED
from app.features.agents.config import AgentConfigList
from app.features.conversations.config import CompactionConfig
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, EventTarget
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.llm import CompletionChunk, CompletionRequest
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
    stream = model.stream
    observed = list[list[JsonValue]]()

    async def watch(request: CompletionRequest) -> AsyncIterator[CompletionChunk]:
        page = await group.events(created.id, 10)
        observed.append([event.content['text'] for event in page.data[1:]])
        async for chunk in stream(request):
            yield chunk

    with patch.object(model, 'stream', watch):
        await service.answer(turn)
    assert observed == [answers[:i] for i in range(len(answers))]
    for i, request in enumerate(model.requests):
        for answer in answers[:i]:
            assert str(request.messages).count(answer) == 1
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


async def test_takeover_fails_after_a_published_answer_without_replaying_it(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    handler, model = discussion(['proposal', ''])
    handler.store = service.transcript
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(handler.router.agents))
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(principal('alice').client, agents=frozenset(handler.router.agents))
    group = service.history(session, owner)
    created = await group.create_group()
    body = CreateEvent.model_validate(
        {
            'target': EventTarget(channel='http-group', chat=str(created.id)),
            'text': 'Plan',
            'respond': True,
            'reply_all': True,
        },
    )
    receipt, _ = await service.create(body, EventPrincipal(owner), 'partial')
    assert receipt.run is not None
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert turn is not None
    with pytest.raises(RuntimeError, match='Discussion interrupted'):
        await service.answer(turn)
    await queue.hand_over(turn, service.clock.now())
    recovered = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert recovered is not None
    assert recovered.blocked
    assert recovered.saved is None
    await queue.end(recovered, STOPPED, service.clock.now())
    run = await session.get(AgentRunRecord, receipt.run.id, populate_existing=True)
    assert run is not None
    assert run.status == 'failed'
    assert len(model.requests) == 2
    page = await group.events(created.id, 10)
    assert [event.content['text'] for event in page.data] == ['Plan', 'proposal']


async def test_http_enforces_configured_limits_before_queueing(
    session: AsyncSession,
) -> None:
    from app.core.exceptions import InvalidRequestError
    from app.features.agents.config import DefaultsConfig
    from app.features.messages.exceptions import ForbiddenAgentError

    service = http_service(session)
    handler, model = discussion(['response'] * 16)
    handler.router.agents = {
        **handler.router.agents,
        'observer': handler.router.agents['scout'],
    }
    handler.defaults = DefaultsConfig.model_validate(
        {
            'discussion': {
                'min_agents': 3,
                'max_agents': 3,
                'min_rounds': 5,
                'max_rounds': 6,
            },
        },
    )
    handler.store = service.transcript
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(handler.router.agents))
    service.config.sections['defaults'] = handler.defaults
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(principal('alice').client, agents=frozenset(handler.router.agents))
    group = service.history(session, owner)
    created = await group.create_group()
    caller = EventPrincipal(owner)
    data = {
        'target': {'channel': 'http-group', 'chat': str(created.id)},
        'text': 'Plan',
        'respond': True,
        'discuss': True,
        'agent': 'scout',
    }
    for rounds in (1, 4, 7):
        with pytest.raises(InvalidRequestError, match='rounds'):
            await service.create(
                CreateEvent.model_validate({**data, 'rounds': rounds}),
                caller,
                None,
            )
    with pytest.raises(ForbiddenAgentError):
        await service.create(
            CreateEvent.model_validate({**data, 'participants': ['scout', 'editor']}),
            caller,
            None,
        )
    assert (await group.events(created.id, 20)).data == []
    receipt, _ = await service.create(
        CreateEvent.model_validate(data),
        caller,
        'inherit',
    )
    assert receipt.run is not None
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert turn is not None
    await service.answer(turn)
    await queue.end(turn, None, service.clock.now())
    assert len(model.requests) == 16
    service.config.sections['defaults'] = DefaultsConfig()
    replay, duplicate = await service.create(
        CreateEvent.model_validate(data),
        caller,
        'inherit',
    )
    assert duplicate
    assert replay.event.id == receipt.event.id


async def test_owner_changes_the_roster_for_subsequent_group_replies(
    session: AsyncSession,
) -> None:
    from app.core.exceptions import InvalidRequestError
    from app.features.conversations.exceptions import ConversationNotFoundError
    from app.features.messages.exceptions import ForbiddenAgentError

    service = http_service(session)
    handler, _ = discussion(['first', 'second'])
    handler.router.agents = {
        **handler.router.agents,
        'observer': handler.router.agents['scout'],
    }
    handler.store = service.transcript
    service.turns = handler
    service.config.sections['agents'] = AgentConfigList(dict(handler.router.agents))
    service.config.sections['compaction'] = CompactionConfig()
    owner = replace(principal('alice').client, agents=frozenset(handler.router.agents))
    member = replace(owner, asserted_user='bob')
    group = service.history(session, owner)
    reader = service.history(session, member)
    created = await group.create_group(['observer'])
    with pytest.raises(ConversationNotFoundError):
        await reader.agents(created.id)
    await group.set_member(created.id, 'bob', present=True)
    assert await reader.agents(created.id) == ['observer']
    with pytest.raises(ConversationNotFoundError):
        await reader.set_agents(created.id, ['editor'])
    with pytest.raises(ForbiddenAgentError):
        await group.set_agents(created.id, ['unknown'])
    assert await group.set_agents(created.id, ['scout', 'editor']) == [
        'editor',
        'scout',
    ]
    session.expire_all()
    assert await reader.agents(created.id) == ['editor', 'scout']
    data = {
        'target': {'channel': 'http-group', 'chat': str(created.id)},
        'text': 'Plan',
        'respond': True,
    }
    with pytest.raises(ForbiddenAgentError):
        await service.create(
            CreateEvent.model_validate({**data, 'agent': 'observer'}),
            EventPrincipal(member),
            None,
        )
    assert not (await group.events(created.id, 10)).data
    await service.create(
        CreateEvent.model_validate({**data, 'reply_all': True}),
        EventPrincipal(member),
        None,
    )
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    assert turn is not None
    await service.answer(turn)
    await queue.end(turn, None, service.clock.now())
    events = await reader.events(created.id, 10)
    assert [event.author_name for event in events.data[1:]] == ['editor', 'scout']
    await group.close(created.id)
    with pytest.raises(InvalidRequestError):
        await group.set_agents(created.id, ['observer'])
