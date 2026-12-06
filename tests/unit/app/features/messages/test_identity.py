import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI

from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TurnServiceContract
from app.features.blobs.contracts import BlobServiceContract
from app.features.identities.contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.entities import AnonymousPrincipal, LinkedPrincipal
from app.features.identities.exceptions import InvalidIdentityLinkError
from app.features.messages.store import ReplayStore
from bin.server import build
from lib.mcp import MCPClientContract
from lib.redis import RedisContract
from lib.result import Err, Ok
from lib.router import RouterContract
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.redis import FakeClient, MemoryReplayStore, make_redis

from .test_http_send import produced
from .test_native_chat import StreamingTurns, api_key, events, make_config

_PRINCIPAL = LinkedPrincipal(
    user_id=UUID(int=31),
    external_identity_id=UUID(int=32),
    handle='fictional',
    memory_scope='prior-memory',
    display_name='Example Person',
)


def headers(user: str | None = 'app-user-1') -> dict[str, str]:
    result = {'Authorization': 'Bearer web-key'}
    if user is not None:
        result['X-Huginn-User'] = user
    return result


@asynccontextmanager
async def client_for(
    turns: StreamingTurns,
    resolver: MagicMock,
    management: MagicMock | None = None,
    blobs: MemoryBlobs | None = None,
) -> AsyncGenerator[httpx2.AsyncClient]:
    application = build()
    with (
        application.use(BlobServiceContract, blobs or MemoryBlobs()),
        application.use(HuginnConfig, make_config(api_key(agent='scout'))),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(ReplayStore, MemoryReplayStore()),
        application.use(TurnServiceContract, turns),
        application.use(IdentityResolutionServiceContract, resolver),
        application.use(
            IdentityManagementServiceContract,
            management or MagicMock(spec=IdentityManagementServiceContract),
        ),
        application.use(
            IdentityLinkingServiceContract,
            management or MagicMock(spec=IdentityLinkingServiceContract),
        ),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app),
                base_url='http://huginn',
            ) as client,
        ):
            yield client


@pytest.mark.parametrize(
    'path',
    ['/v1/chat', '/openai/v1/chat/completions', '/anthropic/v1/messages'],
)
async def test_all_chat_surfaces_use_asserted_identity_and_isolate_threads(
    path: str,
) -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve = AsyncMock(return_value=_PRINCIPAL)
    ask = (
        {'message': 'hello', 'conversation': 'shared-thread'}
        if path == '/v1/chat'
        else {
            'messages': [{'role': 'user', 'content': 'hello'}],
            'user': 'shared-thread',
        }
    )
    async with client_for(turns, resolver) as client:
        first = await client.post(path, headers=headers(), json=ask)
        second = await client.post(path, headers=headers('app-user-2'), json=ask)
        machine = await client.post(path, headers=headers(None), json=ask)
    assert [response.status_code for response in (first, second, machine)] == [
        200,
        200,
        200,
    ]
    assert resolver.resolve.await_args_list[0].args == ('http', 'web', 'app-user-1')
    assert resolver.resolve.await_args_list[1].args == ('http', 'web', 'app-user-2')
    assert resolver.resolve.await_count == 2
    assert turns.requests[0].channel != turns.requests[1].channel
    assert turns.requests[0].chat == turns.requests[1].chat == 'shared-thread'
    prompt = turns.requests[0].prompts[0]
    assert (prompt.actor, prompt.handle, prompt.memory_scope) == (
        _PRINCIPAL.stable_key,
        'fictional',
        'prior-memory',
    )
    assert turns.requests[2].channel == 'web'
    assert turns.requests[2].prompts[0].actor == 'client:web'


async def test_an_unlinked_asserted_user_gets_no_account_bound_memory() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve = AsyncMock(
        return_value=AnonymousPrincipal(
            provider='http',
            realm='web',
            external_user_id='app-user-1',
        ),
    )
    async with client_for(turns, resolver) as client:
        response = await client.post(
            '/v1/chat',
            headers=headers(),
            json={'message': 'hello'},
        )
    assert response.status_code == 200
    prompt = turns.requests[0].prompts[0]
    assert prompt.account is None
    assert prompt.handle is None
    assert prompt.memory_scope is None


@pytest.mark.parametrize('asserted', ['', ' ', 'x' * 257])
async def test_invalid_asserted_identity_is_rejected(asserted: str) -> None:
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    async with client_for(StreamingTurns(), resolver) as client:
        response = await client.post(
            '/v1/chat',
            headers=headers(asserted),
            json={'message': 'hello'},
        )
    assert response.status_code == 400
    resolver.resolve.assert_not_called()


async def test_claim_locks_memory_and_target_to_the_invite() -> None:
    management = MagicMock(spec=IdentityManagementServiceContract)
    management.claim = AsyncMock(return_value=Ok(_PRINCIPAL))
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    async with client_for(StreamingTurns(), resolver, management) as client:
        response = await client.post(
            '/v1/identity/claim',
            headers=headers(),
            json={'code': 'fictional-code', 'handle': 'fictional'},
        )
        tampered = await client.post(
            '/v1/identity/claim',
            headers=headers(),
            json={
                'code': 'fictional-code',
                'handle': 'fictional',
                'memory_scope': 'another-person',
            },
        )
        missing = await client.post(
            '/v1/identity/claim',
            headers=headers(None),
            json={'code': 'fictional-code', 'handle': 'fictional'},
        )
    assert response.status_code == 200
    assert response.json()['handle'] == 'fictional'
    assert tampered.status_code == 422
    assert missing.status_code == 400
    management.claim.assert_awaited_once_with(
        'http',
        'web',
        'app-user-1',
        'fictional',
        credential='fictional-code',
        display_name=None,
    )


async def test_invalid_link_is_a_client_error_and_requires_asserted_identity() -> None:
    management = MagicMock(spec=IdentityLinkingServiceContract)
    management.link = AsyncMock(
        return_value=Err(InvalidIdentityLinkError('realm_mismatch')),
    )
    async with client_for(
        StreamingTurns(),
        MagicMock(spec=IdentityResolutionServiceContract),
        management,
    ) as client:
        response = await client.post(
            '/v1/identity/link',
            headers=headers(),
            json={'code': 'fictional-code'},
        )
        missing = await client.post(
            '/v1/identity/link',
            headers=headers(None),
            json={'code': 'fictional-code'},
        )
    assert response.status_code == 400
    assert missing.status_code == 400
    management.link.assert_awaited_once_with(
        'fictional-code',
        'http',
        'web',
        'app-user-1',
    )


async def test_replay_budget_stops_a_busy_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('app.features.messages.replay._MAX_BYTES', 512)
    turns = StreamingTurns(*['x' * 100] * 1024)
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        ask = {'message': 'hello', 'resumable': True}
        refused = await client.post('/v1/chat', json=ask, headers=headers(None))
        assert refused.status_code == 400
        first = await client.post('/v1/chat', json=ask, headers=headers())
        assert first.status_code == 200
        assert events(first.text)[-1] == (
            'error',
            '{"message": "Replay limit exceeded"}',
        )
        path = '/v1/chat/turns/' + first.headers['X-Huginn-Turn'] + '/events'
        invalid = await client.get(path, headers={**headers(), 'Last-Event-ID': '9999'})
        assert invalid.status_code == 400
        replay = await client.get(path, headers=headers())
        assert replay.text == first.text
        assert len(turns.requests) == 1


async def test_a_retried_request_with_the_same_key_gets_the_same_turn() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    ask = {'message': 'hello', 'resumable': True}
    keyed = {**headers(), 'Idempotency-Key': 'send-1'}
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        first = await client.post('/v1/chat', json=ask, headers=keyed)
        retry = await client.post('/v1/chat', json=ask, headers=keyed)

    assert retry.status_code == 200
    assert retry.headers['X-Huginn-Turn'] == first.headers['X-Huginn-Turn']
    assert retry.text == first.text
    assert len(turns.requests) == 1


async def test_a_key_reused_for_another_request_is_a_conflict() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    keyed = {**headers(), 'Idempotency-Key': 'send-1'}
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        await client.post(
            '/v1/chat',
            json={'message': 'hello', 'resumable': True},
            headers=keyed,
        )
        other = await client.post(
            '/v1/chat',
            json={'message': 'goodbye', 'resumable': True},
            headers=keyed,
        )

    assert other.status_code == 409
    assert other.json()['error'] == 'IDEMPOTENCY_CONFLICT'
    assert len(turns.requests) == 1


async def test_a_key_belongs_to_the_asserted_user_that_sent_it() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    ask = {'message': 'hello', 'resumable': True}
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        mine = await client.post(
            '/v1/chat',
            json=ask,
            headers={**headers(), 'Idempotency-Key': 'send-1'},
        )
        theirs = await client.post(
            '/v1/chat',
            json=ask,
            headers={**headers('app-user-2'), 'Idempotency-Key': 'send-1'},
        )

    assert theirs.status_code == 200
    assert theirs.headers['X-Huginn-Turn'] != mine.headers['X-Huginn-Turn']
    assert len(turns.requests) == 2


async def test_concurrent_requests_with_one_key_run_one_turn() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    ask = {'message': 'hello', 'resumable': True}
    keyed = {**headers(), 'Idempotency-Key': 'send-1'}
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        # NOTE: the container resolves lazily and not concurrently, so it is warmed first
        await client.post('/v1/chat', json={'message': 'warm'}, headers=headers())
        turns.requests.clear()
        answers = await asyncio.gather(
            *(client.post('/v1/chat', json=ask, headers=keyed) for _ in range(4)),
        )

    assert len({answer.headers['X-Huginn-Turn'] for answer in answers}) == 1
    assert len({answer.text for answer in answers}) == 1
    assert len(turns.requests) == 1


async def test_a_key_needs_a_resumable_turn_and_a_wellformed_value() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        plain = await client.post(
            '/v1/chat',
            json={'message': 'hello'},
            headers={**headers(), 'Idempotency-Key': 'send-1'},
        )
        spaced = await client.post(
            '/v1/chat',
            json={'message': 'hello', 'resumable': True},
            headers={**headers(), 'Idempotency-Key': 'two words'},
        )

    assert (plain.status_code, spaced.status_code) == (400, 422)
    assert turns.requests == []


async def test_a_request_refused_before_its_turn_gives_the_key_back() -> None:
    turns = StreamingTurns()
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    keyed = {**headers(), 'Idempotency-Key': 'send-1'}
    async with client_for(turns, resolver) as client, asyncio.timeout(5):
        refused = await client.post(
            '/v1/chat',
            json={'message': 'hello', 'resumable': True, 'agent': 'nobody'},
            headers=keyed,
        )
        sent = await client.post(
            '/v1/chat',
            json={'message': 'hello', 'resumable': True},
            headers=keyed,
        )

    assert refused.status_code == 403
    assert sent.status_code == 200
    assert len(turns.requests) == 1


async def test_uploaded_and_generated_files_belong_to_the_asserted_user() -> None:
    blobs = MemoryBlobs()
    artifact = await produced(blobs)
    turns = StreamingTurns(artifacts=(artifact,))
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve.return_value = _PRINCIPAL
    async with client_for(turns, resolver, blobs=blobs) as client:
        file = {'file': ('source.csv', b'a,b\n1,2\n', 'text/csv')}
        uploaded = await client.post('/v1/blobs', headers=headers(), files=file)
        ask = {'message': 'read', 'attachments': [{'blob': uploaded.json()['id']}]}
        answered = await client.post('/v1/chat', headers=headers(), json=ask)
        assert answered.status_code == 200
        for identifier in (uploaded.json()['id'], artifact.blob):
            path = '/v1/blobs/' + identifier
            assert (await client.get(path, headers=headers())).status_code == 200
            for outsider in (headers('app-user-2'), headers(None)):
                assert (await client.get(path, headers=outsider)).status_code == 404
                denied = await client.post(
                    '/v1/chat',
                    headers=outsider,
                    json={'message': 'read', 'attachments': [{'blob': identifier}]},
                )
                assert denied.status_code == 404
        legacy = await client.post('/v1/blobs', headers=headers(None), files=file)
        path = '/v1/blobs/' + legacy.json()['id']
        assert (await client.get(path, headers=headers(None))).status_code == 200
        assert (
            await client.get(path, headers=headers('app-user-2'))
        ).status_code == 404
