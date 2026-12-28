import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.agents.config import RouterConfig
from app.features.auth.config import ApiKeyToolsConfig
from tests.helpers.http_api import (
    _CREDENTIAL,
    StreamingTurns,
    api_key,
    make_config,
)

from .test_event_inbound_pg import inbound_client

pytestmark = pytest.mark.integration


async def test_event_request_forwards_max_completion_tokens(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
                'max_completion_tokens': 4096,
            },
        )

    assert response.status_code == 201
    assert turns.requests[0].max_completion_tokens == 4096


async def test_a_request_may_continue_a_conversation_it_names(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert turns.requests[0].chat == 'c-1'
    assert turns.requests[0].channel == 'web'


async def test_the_turn_is_attributed_to_the_key_that_opened_it(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    prompt = turns.requests[0].prompts[0]
    assert (prompt.text, prompt.actor) == ('hello', 'service:web')


async def test_a_request_may_name_an_agent_the_key_allows(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(session, make_config(api_key()), turns) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
                'agent': 'concierge',
            },
        )

    assert response.status_code == 201
    assert turns.requests[0].policy.agent == 'concierge'
    assert turns.requests[0].policy.allowed == frozenset({'scout', 'concierge'})


async def test_a_request_for_an_agent_the_key_may_not_use_is_forbidden(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agents=('concierge',))),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
                'agent': 'scout',
            },
        )

    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_AGENT'
    assert turns.requests == []


async def test_a_key_that_pins_no_agent_and_cannot_route_is_a_bad_request(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(session, make_config(api_key()), turns) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert response.status_code == 400
    assert response.json()['error'] == 'UNROUTABLE_REQUEST'
    assert turns.requests == []


async def test_a_key_with_a_router_leaves_the_agent_to_the_router(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()
    key = api_key(
        router=RouterConfig(
            fallback='concierge',
        ),
    )

    async with inbound_client(session, make_config(key), turns) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert response.status_code == 201
    policy = turns.requests[0].policy
    assert policy.agent is None
    assert policy.selection is not None
    assert policy.selection.fallback == 'concierge'


async def test_a_denied_tool_travels_with_the_turn(session: AsyncSession) -> None:
    turns = StreamingTurns()
    key = api_key(agent='scout', tools=ApiKeyToolsConfig(deny=('dangerous-tool',)))

    async with inbound_client(session, make_config(key), turns) as client:
        await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert turns.requests[0].denied_tools == frozenset({'dangerous-tool'})


async def test_an_unauthenticated_request_never_reaches_a_turn(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        missing = await client.post(
            '/v1/events',
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )
        wrong = await client.post(
            '/v1/events',
            headers={'Authorization': 'Bearer nope'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert (missing.status_code, wrong.status_code) == (401, 401)
    assert turns.requests == []


async def test_a_second_turn_on_a_busy_conversation_is_rejected(
    session: AsyncSession,
) -> None:
    # A busy chat must return a conflict before starting another turn.
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        first = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'first',
            },
        )
        assert first.status_code == 201
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
            },
        )

    assert response.status_code == 409
    assert response.json()['error'] == 'CONVERSATION_BUSY'
    assert [request.prompts[0].text for request in turns.requests] == ['first']


async def test_a_request_with_no_message_is_rejected_before_a_turn(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
            },
        )

    assert response.status_code == 422
    assert turns.requests == []


async def test_an_unknown_field_in_the_request_is_rejected(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers={'Authorization': f'Bearer {_CREDENTIAL}'},
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hello',
                'temperature': 0.7,
            },
        )

    assert response.status_code == 422
    assert turns.requests == []


async def test_model_choices_survive_replay_and_only_create_one_run(
    session: AsyncSession,
) -> None:
    from uuid import UUID

    from app.features.runs.sources.sqlalchemy import AgentRunRecord
    from tests.helpers.http_api import model_config

    turns = StreamingTurns()
    headers = {'Authorization': f'Bearer {_CREDENTIAL}', 'Idempotency-Key': 'options'}
    body = {
        'target': {'channel': 'http', 'chat': 'options'},
        'text': 'hello',
        'respond': True,
        'model': 'google/gemini-2.5-pro',
        'effort': 'none',
    }
    async with inbound_client(session, model_config(), turns) as client:

        async def send(**changes: str) -> httpx2.Response:
            return await client.post(
                '/v1/events',
                headers=headers,
                json={**body, **changes},
            )

        assert (await send(model='gateway/hidden')).status_code == 403
        assert (await send()).status_code == 422
        first = await send(model='gateway/vendor/model')
        assert first.status_code == 201
        replay = await send(model='gateway/vendor/model')
        assert replay.status_code == 200
        assert first.json()['run'] == replay.json()['run']
        for change in (
            {'model': 'gateway/vendor/model', 'effort': 'high'},
            {'effort': 'high'},
        ):
            assert (await send(**change)).json()['error'] == 'IDEMPOTENCY_MISMATCH'
    assert len(turns.requests) == 1
    turn = turns.requests[0]
    assert (turn.model, turn.effort) == ('gateway/vendor/model', 'none')
    run = await session.get(AgentRunRecord, UUID(first.json()['run']['id']))
    assert run is not None
    assert run.payload == {'model': turn.model, 'effort': turn.effort}
