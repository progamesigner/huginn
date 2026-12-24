import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.runs import LocalRunsContract, RunClaim, RunStreamContract
from app.core.channels import conversation_channel
from app.core.config.providers import PROVIDERS, ProviderConfigList
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TurnServiceContract
from app.features.auth.config import API_KEYS, ApiKeyConfigList, ApiKeyRunsConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList
from app.features.conversations.entities import Part
from app.features.conversations.repositories import ConversationRepository
from app.features.identities.contracts import IdentityMenuRefreshServiceContract
from app.features.identities.registration import RegistrationService
from app.features.identities.repositories import IdentityRepository
from app.features.identities.tokens import IdentityTokenCodec
from app.features.messages.events import EventHTTP
from app.features.runs.supervisor import RunSupervisor
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.mcp import MCPClientContract
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockManager
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.conversation_events import seed_events
from tests.helpers.http_api import StreamingTurns, api_key, asgi_app, make_config
from tests.helpers.redis import FakeClient, make_redis

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures('_migrated')
async def test_http_registration_display_name_link_and_chat_share_real_identity(
    session: AsyncSession,
) -> None:
    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        async with session.begin_nested():
            yield session

    @asynccontextmanager
    async def reading() -> AsyncGenerator[AsyncSession]:
        yield session

    database = MagicMock(spec=DatabaseContract)
    database.transaction = transaction
    database.session = reading
    tokens = IdentityTokenCodec(b'i' * 32)
    suffix = uuid4().hex
    handle, memory = 'person-' + suffix, 'prior-' + suffix
    external = 'app-person-' + suffix
    turns = StreamingTurns()
    config = make_config(
        api_key(agent='scout').model_copy(
            update={'runs': ApiKeyRunsConfig(executors=())},
        ),
    )
    config = replace(
        config,
        sections={
            **config.sections,
            PROVIDERS.key: ProviderConfigList({}),
            CHANNELS.key: ChannelConfigList(
                {
                    'other-bot': ChannelConfig(kind='telegram'),
                },
            ),
        },
    )
    async with database.transaction() as registration_session:
        invitation = await RegistrationService(
            IdentityRepository(registration_session, GUIDManager(), ClockManager()),
            tokens,
        ).issue(
            'http',
            'web',
            timedelta(minutes=10),
            'test-operator',
            existing_scope=memory,
        )
    refresh = AsyncMock(spec=IdentityMenuRefreshServiceContract)
    refresh.refresh_account.side_effect = RuntimeError('menu unavailable')
    application = build()
    stream = AsyncMock(spec=RunStreamContract)
    stream.append.return_value = 1
    with (
        application.use(DatabaseContract, database),
        application.use(IdentityMenuRefreshServiceContract, refresh),
        application.use(IdentityTokenCodec, tokens),
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, config),
        application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(TurnServiceContract, turns),
        application.use(RunStreamContract, stream),
        application.use(RunSupervisor, AsyncMock(spec=RunSupervisor)),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        service = application.resolve(EventHTTP)
        try:
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app),
                    base_url='http://huginn',
                ) as client,
            ):
                headers = {
                    'Authorization': 'Bearer web-key',
                    'X-Huginn-User': external,
                }
                claimed = await client.post(
                    '/v1/identity/claim',
                    headers=headers,
                    json={'code': invitation.token, 'handle': handle},
                )
                assert claimed.status_code == 200
                account = claimed.json()['account']
                renamed = await client.patch(
                    '/v1/identity',
                    headers=headers,
                    json={'display_name': 'Fictional Display Name'},
                )
                assert renamed.status_code == 200
                assert renamed.json()['display_name'] == 'Fictional Display Name'
                assert renamed.json()['account'] == account
                configured = await client.patch(
                    '/v1/identity',
                    headers=headers,
                    json={'locale': 'ZH-tw', 'time_zone': 'Asia/Taipei'},
                )
                assert configured.status_code == 200
                assert configured.json()['locale'] == 'zh-TW'
                assert configured.json()['time_zone'] == 'Asia/Taipei'
                refresh.refresh_account.assert_awaited_once_with(UUID(account))
                refused = await client.patch(
                    '/v1/identity',
                    headers=headers,
                    json={'display_name': 'Must not be saved', 'time_zone': '+08:00'},
                )
                assert refused.status_code == 422
                preserved = await client.get('/v1/identity', headers=headers)
                assert preserved.json()['display_name'] == 'Fictional Display Name'
                link = await client.post(
                    '/v1/identity/invite',
                    headers=headers,
                    json={'target': 'http:web'},
                )
                assert link.status_code == 200
                other = {**headers, 'X-Huginn-User': 'second-' + external}
                linked = await client.post(
                    '/v1/identity/link',
                    headers=other,
                    json={'code': link.json()['code']},
                )
                assert linked.status_code == 200
                assert linked.json()['account'] == account
                assert linked.json()['locale'] == 'zh-TW'
                assert linked.json()['time_zone'] == 'Asia/Taipei'
                cleared = await client.patch(
                    '/v1/identity',
                    headers=other,
                    json={'locale': None},
                )
                assert cleared.status_code == 200
                assert cleared.json()['locale'] is None
                assert refresh.refresh_account.await_count == 2
                assert cleared.json()['time_zone'] == 'Asia/Taipei'
                response = await client.post(
                    '/v1/events',
                    headers=other,
                    json={
                        'text': 'hello',
                        'respond': True,
                        'target': {'channel': 'http', 'chat': suffix},
                    },
                )
                assert response.status_code == 201
                assert response.json()['event']['author'] == 'user'
                await asyncio.gather(*tuple(application.resolve(EventHTTP).tasks))
                await application.resolve(LocalRunsContract).finish(
                    RunClaim(run=UUID(response.json()['run']['id']), number=1),
                    'succeeded',
                )
                principal = turns.requests[0].prompts[0]
                assert (
                    principal.account,
                    principal.handle,
                    principal.memory_scope,
                ) == (account, handle, memory)
                wrong_target = await client.post(
                    '/v1/identity/invite',
                    headers=headers,
                    json={'target': 'absent-bot'},
                )
                assert wrong_target.status_code == 400
                unlinked = await client.post(
                    '/v1/identity/invite',
                    headers={**headers, 'X-Huginn-User': 'anonymous-' + external},
                    json={'target': 'other-bot'},
                )
                assert unlinked.status_code == 400
        finally:
            await service.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_conversation_reads_are_paged_and_scoped_to_the_http_user(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    user = uuid4().hex
    key = api_key(agent='scout')
    config = make_config(key)
    config = replace(
        config,
        sections={
            **config.sections,
            API_KEYS.key: ApiKeyConfigList(
                {
                    'web': key,
                    'other': key.model_copy(update={'token': SecretStr('other-key')}),
                },
            ),
        },
    )
    owner = ApiClient(key='web', agents=frozenset({'scout'}), asserted_user=user)
    channel = conversation_channel(owner)
    question = Part(
        role='user',
        kind='text',
        payload={'text': 'hello', 'actor': 'private actor'},
    )
    async with database.transaction() as session:
        repo = ConversationRepository(session, GUIDManager(), ClockManager())
        old = await repo.get_or_create(channel, 'older')
        await seed_events(repo, old, 'scout', [question])
        thread = await repo.get_or_create(channel, 'shared/custom')
        await seed_events(repo, thread, 'scout', [question])
        await seed_events(
            repo,
            thread,
            'scout',
            [
                Part(role='system', kind='text', payload={'text': 'private system'}),
                Part(
                    role='user',
                    kind='text',
                    payload={'text': 'template body', 'display_text': '/hello'},
                ),
                Part(
                    role='assistant',
                    kind='image',
                    payload={
                        'text': '/hello',
                        'blob': 'file',
                        'mime': 'image/png',
                        'extracted_blob': 'private',
                    },
                ),
            ],
        )
        await seed_events(
            repo,
            thread,
            'scout',
            [
                Part(
                    role='assistant',
                    kind='summary',
                    payload={'text': 'private summary'},
                ),
            ],
        )
        for private_channel in (
            conversation_channel(replace(owner, asserted_user=user + '2')),
            conversation_channel(replace(owner, key='other')),
            'web',
        ):
            hidden = await repo.get_or_create(private_channel, 'hidden-' + user)
            await seed_events(repo, hidden, 'scout', [question])
    headers = {'Authorization': 'Bearer web-key', 'X-Huginn-User': user}
    listing = '/v1/conversations'
    detail = ''
    try:
        async with asgi_app(config, StreamingTurns()) as app:
            with app.state.container.use(DatabaseContract, database):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url='http://huginn',
                ) as client:
                    assert (await client.get(listing)).status_code == 401
                    service_listing = await client.get(
                        listing,
                        headers={'Authorization': 'Bearer web-key'},
                    )
                    assert service_listing.status_code == 200
                    assert all(
                        item['target']['channel'] == 'http'
                        for item in service_listing.json()['data']
                    )
                    first = await client.get(
                        listing,
                        headers=headers,
                        params={'limit': 1},
                    )
                    assert first.status_code == 200, first.text
                    (item,) = first.json()['data']
                    detail = listing + '/' + item['id']
                    assert (item['target']['chat'], item['preview']) == (
                        'shared/custom',
                        '/hello',
                    )
                    last = (
                        await client.get(
                            listing,
                            headers=headers,
                            params={'cursor': first.json()['next_cursor']},
                        )
                    ).json()
                    assert [row['target']['chat'] for row in last['data']] == [
                        'older',
                    ]
                    assert last['next_cursor'] is None
                    history = await client.get(
                        detail + '/events',
                        headers=headers,
                        params={'limit': 1},
                    )
                    assert history.status_code == 200, history.text
                    (event,) = history.json()['data']
                    assert event['content']['text'] == 'hello'
                    assert event['seq'] == 1
                    assert 'private actor' not in history.text
                    earlier = (
                        await client.get(
                            detail + '/events',
                            headers=headers,
                            params={'cursor': history.json()['next_cursor']},
                        )
                    ).json()
                    assert any(
                        event['content'].get('text') == '/hello'
                        for event in earlier['data']
                    )
                    assert earlier['next_cursor'] is None
                    for outsider in (
                        {**headers, 'X-Huginn-User': user + '2'},
                        {**headers, 'Authorization': 'Bearer other-key'},
                    ):
                        denial = await client.get(detail, headers=outsider)
                        missing = await client.get(
                            listing + '/' + str(uuid4()),
                            headers=outsider,
                        )
                        assert denial.status_code == missing.status_code == 404
                        assert denial.json()['error'] == missing.json()['error']
                    async with database.transaction() as session:
                        await ConversationRepository(
                            session,
                            GUIDManager(),
                            ClockManager(),
                        ).reset(thread, thread.compact_version)
                    assert (await client.get(detail, headers=headers)).json()[
                        'ended_at'
                    ] is not None
                    visible = (await client.get(listing, headers=headers)).json()
                    assert any(row['id'] == item['id'] for row in visible['data'])
    finally:
        await database.dispose()
