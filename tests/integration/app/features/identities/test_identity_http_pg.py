from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from app.contracts.auth import ApiClient
from app.core.channels import conversation_channel
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TurnServiceContract
from app.features.auth.config import API_KEYS, ApiKeyConfigList
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList
from app.features.conversations.entities import Part
from app.features.conversations.repositories import ConversationRepository
from app.features.identities.registration import RegistrationService
from app.features.identities.repositories import IdentityRepository
from app.features.identities.tokens import IdentityTokenCodec
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.mcp import MCPClientContract
from lib.redis import RedisContract
from lib.router import RouterContract
from lib.temporal import ClockManager
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.messages.test_native_chat import (
    StreamingTurns,
    api_key,
    asgi_app,
    make_config,
)

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures('_migrated')
async def test_http_registration_display_name_link_and_chat_share_real_identity(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    tokens = IdentityTokenCodec(b'i' * 32)
    suffix = uuid4().hex
    handle, memory = 'person-' + suffix, 'prior-' + suffix
    external = 'app-person-' + suffix
    turns = StreamingTurns()
    config = make_config(api_key(agent='scout'))
    config = replace(
        config,
        sections={
            **config.sections,
            CHANNELS.key: ChannelConfigList(
                {
                    'other-bot': ChannelConfig(kind='telegram'),
                },
            ),
        },
    )
    async with database.transaction() as session:
        invitation = await RegistrationService(
            IdentityRepository(session, GUIDManager(), ClockManager()),
            tokens,
        ).issue(
            'http',
            'web',
            timedelta(minutes=10),
            'test-operator',
            existing_scope=memory,
        )
    application = build()
    try:
        with (
            application.use(DatabaseContract, database),
            application.use(IdentityTokenCodec, tokens),
            application.use(BlobServiceContract, MemoryBlobs()),
            application.use(HuginnConfig, config),
            application.use(MCPClientContract, MagicMock(spec=MCPClientContract)),
            application.use(RedisContract, make_redis(FakeClient())),
            application.use(TurnServiceContract, turns),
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
                response = await client.post(
                    '/v1/chat',
                    headers=other,
                    json={'message': 'hello'},
                )
                assert response.status_code == 200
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
        await database.dispose()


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
        await repo.append_turn(old, 'scout', [question])
        thread = await repo.get_or_create(channel, 'shared/custom')
        await repo.append_turn(thread, 'scout', [question])
        await repo.append_turn(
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
                        'blob': 'file',
                        'mime': 'image/png',
                        'extracted_blob': 'private',
                    },
                ),
            ],
        )
        await repo.append_turn(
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
            await repo.append_turn(hidden, 'scout', [question])
    headers = {'Authorization': 'Bearer web-key', 'X-Huginn-User': user}
    listing = '/v1/conversations'
    detail = listing + '/shared/custom'
    try:
        async with asgi_app(config, StreamingTurns()) as app:
            with app.state.container.use(DatabaseContract, database):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url='http://huginn',
                ) as client:
                    assert (await client.get(listing)).status_code == 401
                    assert (
                        await client.get(
                            listing,
                            headers={'Authorization': 'Bearer web-key'},
                        )
                    ).status_code == 400
                    first = await client.get(
                        listing,
                        headers=headers,
                        params={'limit': 1},
                    )
                    assert first.status_code == 200, first.text
                    (item,) = first.json()['conversations']
                    assert (item['conversation'], item['preview']) == (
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
                    assert [row['conversation'] for row in last['conversations']] == [
                        'older',
                    ]
                    assert last['next_cursor'] is None
                    history = await client.get(
                        detail,
                        headers=headers,
                        params={'limit': 1},
                    )
                    assert history.status_code == 200, history.text
                    (turn,) = history.json()['turns']
                    assert [part['kind'] for part in turn['parts']] == ['text', 'image']
                    assert turn['parts'][0]['text'] == '/hello'
                    assert turn['parts'][1]['blob'] == 'file'
                    assert 'private' not in history.text
                    assert 'template body' not in history.text
                    earlier = (
                        await client.get(
                            detail,
                            headers=headers,
                            params={'cursor': history.json()['next_cursor']},
                        )
                    ).json()
                    assert earlier['turns'][0]['parts'][0]['text'] == 'hello'
                    assert earlier['next_cursor'] is None
                    for outsider in (
                        {**headers, 'X-Huginn-User': user + '2'},
                        {**headers, 'Authorization': 'Bearer other-key'},
                    ):
                        denial = await client.get(detail, headers=outsider)
                        missing = await client.get(
                            listing + '/missing',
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
                        'turns'
                    ] == []
                    visible = (await client.get(listing, headers=headers)).json()
                    assert [
                        row['conversation'] for row in visible['conversations']
                    ] == ['older']
    finally:
        await database.dispose()
