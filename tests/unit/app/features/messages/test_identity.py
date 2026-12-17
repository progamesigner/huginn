from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import JsonValue

from app.core.config.registry import HuginnConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.identities.contracts import (
    IdentityLinkingServiceContract,
    IdentityManagementServiceContract,
    IdentityResolutionServiceContract,
)
from app.features.identities.entities import AnonymousPrincipal, LinkedPrincipal
from app.features.identities.exceptions import InvalidIdentityLinkError
from app.features.messages.events import EventHTTP
from bin.server import build
from lib.result import Err, Ok
from lib.router import RouterContract
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.http_api import api_key, make_config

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
    resolver: MagicMock,
    management: MagicMock | None = None,
) -> AsyncGenerator[httpx2.AsyncClient]:
    application = build()
    with (
        application.use(BlobServiceContract, MemoryBlobs()),
        application.use(HuginnConfig, make_config(api_key(agent='scout'))),
        application.use(EventHTTP, AsyncMock(spec=EventHTTP)),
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
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app),
            base_url='http://huginn',
        ) as client:
            yield client


@pytest.mark.parametrize('linked', [False, True])
async def test_event_author_resolves_only_the_asserted_identity(linked: bool) -> None:
    from app.contracts.auth import ApiClient
    from app.core.channels import conversation_channel
    from app.features.messages.event_auth import EventPrincipal

    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    resolver.resolve = AsyncMock(
        return_value=_PRINCIPAL
        if linked
        else AnonymousPrincipal(
            provider='http',
            realm='web',
            external_user_id='app-user-1',
        ),
    )
    service = object.__new__(EventHTTP)
    service.identities = resolver
    namespaces = set()
    for user in ('app-user-1', 'app-user-2', None):
        caller = EventPrincipal(
            ApiClient(
                key='web',
                agents=frozenset(),
                asserted_user=user,
            ),
        )
        author, account = await service.author(caller)
        namespaces.add(conversation_channel(caller.client))
        if user is None:
            assert author == {'author': 'service', 'api_key': 'web'}
            assert account is None
        elif linked:
            assert account == _PRINCIPAL
            assert author == {
                'author': 'user',
                'account_id': str(_PRINCIPAL.user_id),
                'actor_external_id': None,
                'actor_name': _PRINCIPAL.display_name,
            }
        else:
            assert account is None
            assert author['author'] == 'user'
            assert author['account_id'] is None
            assert (
                author['actor_external_id'] == resolver.resolve.return_value.stable_key
            )
    assert len(namespaces) == 3
    assert resolver.resolve.await_args_list[0].args == ('http', 'web', 'app-user-1')
    assert resolver.resolve.await_args_list[1].args == ('http', 'web', 'app-user-2')
    assert resolver.resolve.await_count == 2


@pytest.mark.parametrize('asserted', ['', ' ', 'x' * 257])
async def test_invalid_asserted_identity_is_rejected(asserted: str) -> None:
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    async with client_for(resolver) as client:
        response = await client.post(
            '/v1/events',
            headers=headers(asserted),
            json={'text': 'hello', 'target': {'channel': 'http', 'chat': 'thread'}},
        )
    assert response.status_code == 400
    resolver.resolve.assert_not_called()


async def test_claim_locks_memory_and_target_to_the_invite() -> None:
    management = MagicMock(spec=IdentityManagementServiceContract)
    management.claim = AsyncMock(return_value=Ok(_PRINCIPAL))
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    async with client_for(resolver, management) as client:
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


async def test_settings_patch_returns_the_updated_principal_without_a_second_read() -> (
    None
):
    resolver = MagicMock(spec=IdentityResolutionServiceContract)
    management = MagicMock(spec=IdentityManagementServiceContract)
    updated = _PRINCIPAL.model_copy(
        update={'locale': 'zh-TW', 'time_zone': 'Asia/Taipei'},
    )
    management.update_settings = AsyncMock(return_value=updated)
    async with client_for(resolver, management) as client:
        response = await client.patch(
            '/v1/identity',
            headers=headers(),
            json={'locale': 'zh-tw', 'time_zone': 'Asia/Taipei'},
        )
        cleared = await client.patch(
            '/v1/identity',
            headers=headers(),
            json={'locale': None},
        )
    assert response.status_code == 200
    assert response.json()['locale'] == 'zh-TW'
    assert response.json()['time_zone'] == 'Asia/Taipei'
    assert cleared.status_code == 200
    assert management.update_settings.await_args_list[0].kwargs == {
        'locale': 'zh-TW',
        'time_zone': 'Asia/Taipei',
    }
    assert management.update_settings.await_args_list[1].kwargs == {'locale': None}
    resolver.resolve.assert_not_called()


@pytest.mark.parametrize(
    'body',
    [
        {},
        {'timezone': 'UTC'},
        {'display_name': 'Ada', 'timezone': 'UTC'},
        {'display_name': None},
        {'display_name': ''},
        {'locale': 'fr'},
        {'locale': 1},
        {'time_zone': '+08:00'},
        {'time_zone': '/etc/passwd'},
    ],
)
async def test_invalid_settings_patch_rejects_the_whole_request(
    body: dict[str, JsonValue],
) -> None:
    management = MagicMock(spec=IdentityManagementServiceContract)
    async with client_for(
        MagicMock(spec=IdentityResolutionServiceContract),
        management,
    ) as client:
        response = await client.patch('/v1/identity', headers=headers(), json=body)
    assert response.status_code == 422
    management.update_settings.assert_not_called()


async def test_unlinked_settings_patch_is_a_client_error() -> None:
    management = MagicMock(spec=IdentityManagementServiceContract)
    management.update_settings = AsyncMock(
        side_effect=ValueError('link your account first'),
    )
    async with client_for(
        MagicMock(spec=IdentityResolutionServiceContract),
        management,
    ) as client:
        response = await client.patch(
            '/v1/identity',
            headers=headers(),
            json={'locale': 'ko'},
        )
    assert response.status_code == 400
