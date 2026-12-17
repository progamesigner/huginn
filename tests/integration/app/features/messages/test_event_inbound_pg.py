import asyncio
import json
from base64 import b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config.registry import HuginnConfig
from app.features.auth.config import API_KEYS, ApiKeyConfigList, ApiKeyRunsConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.services import BlobService
from app.features.channels.contracts import AttachmentReadingServiceContract
from app.features.messages.attachments import AttachmentIntake
from app.features.messages.events import EventHTTP
from bin.server import build
from lib.database import DatabaseContract
from lib.redis.scripts import RELEASE
from lib.router import RouterContract
from tests.helpers.http_api import BusyClient, StreamingTurns, api_key, make_config
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.messages.test_http_send import _OTHER, bearer, two_keys

from .test_event_http_pg import http_service

pytestmark = pytest.mark.integration
_PNG = b'\x89PNG\r\n\x1a\n not really a png'
_CSV = b'name,qty\napple,3\n'


def inline(data: bytes, **extra: object) -> dict[str, object]:
    return {'data': b64encode(data).decode(), **extra}


@asynccontextmanager
async def inbound_client(
    session: AsyncSession,
    config: HuginnConfig,
    turns: StreamingTurns,
    redis: MagicMock | None = None,
) -> AsyncGenerator[httpx2.AsyncClient]:
    service = http_service(session)
    config = replace(
        config,
        sections={
            **config.sections,
            API_KEYS.key: ApiKeyConfigList(
                {
                    name: key.model_copy(
                        update={'runs': ApiKeyRunsConfig(executors=())},
                    )
                    for name, key in config.section(API_KEYS).root.items()
                },
            ),
        },
    )
    service.config = config
    service.blobs = BlobService(service.database, service.guid, service.clock)
    service.redis = redis or make_redis(FakeClient())
    service.turns = turns

    application = build()
    with (
        application.use(HuginnConfig, config),
        application.use(BlobServiceContract, service.blobs),
        application.use(EventHTTP, service),
        application.use(DatabaseContract, service.database),
    ):
        service.intake = AttachmentIntake(
            service.blobs,
            application.resolve(AttachmentReadingServiceContract),
        )
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        try:
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app),
                base_url='http://huginn',
            ) as client:
                yield client
            await asyncio.gather(*tuple(service.tasks))
        finally:
            await service.dispose()


async def test_an_uploaded_blob_rides_along_with_the_responding_event(
    session: AsyncSession,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        uploaded = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'file': ('photo.png', _PNG, 'image/png')},
        )
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'what is this?',
                'attachments': [{'blob': uploaded.json()['id']}],
            },
        )

    assert response.status_code == 201
    (attachment,) = turns.requests[0].prompts[0].attachments
    assert (attachment.kind, attachment.mime, attachment.data) == (
        'image',
        'image/png',
        _PNG,
    )
    assert attachment.reference == uploaded.json()['id']


async def test_an_inline_image_needs_no_upload(session: AsyncSession) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': '',
                'attachments': [inline(_PNG, mime='image/gif')],
            },
        )

    assert response.status_code == 201
    (attachment,) = turns.requests[0].prompts[0].attachments
    assert (attachment.kind, attachment.mime) == ('image', 'image/png')
    assert turns.requests[0].prompts[0].text == ''


async def test_an_inline_document_is_read_before_the_turn(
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
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'sum it',
                'attachments': [inline(_CSV, name='stock.csv')],
            },
        )

    (attachment,) = turns.requests[0].prompts[0].attachments
    assert (attachment.kind, attachment.mime, attachment.name) == (
        'document',
        'text/csv',
        'stock.csv',
    )
    assert attachment.transcript is not None
    assert 'apple' in attachment.transcript
    assert attachment.document_text is not None


async def test_a_remote_file_is_refused_and_pointed_at_the_upload(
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
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [{'url': 'https://169.254.169.254/'}],
            },
        )

    assert response.status_code == 400
    assert response.json()['error'] == 'INVALID_ATTACHMENT'
    assert '/v1/blobs' in response.json()['detail']
    assert turns.requests == []


async def test_another_keys_blob_is_not_found(session: AsyncSession) -> None:
    turns = StreamingTurns()

    async with inbound_client(session, two_keys(), turns) as client:
        uploaded = await client.post(
            '/v1/blobs',
            headers=bearer(_OTHER),
            files={'file': ('photo.png', _PNG, 'image/png')},
        )
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [{'blob': uploaded.json()['id']}],
            },
        )

    assert response.status_code == 404
    assert response.json()['error'] == 'BLOB_NOT_FOUND'
    assert turns.requests == []


async def test_the_same_bytes_keep_each_keys_own_name(session: AsyncSession) -> None:
    turns = StreamingTurns()

    async with inbound_client(session, two_keys(), turns) as client:
        first = await client.post(
            '/v1/blobs',
            headers=bearer(_OTHER),
            files={'file': ('secret-plan.csv', _CSV, 'text/csv')},
        )
        second = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'file': ('notes.csv', _CSV, 'text/csv')},
        )
        fetched = await client.get(
            f'/v1/blobs/{second.json()["id"]}',
            headers=bearer(),
        )
        await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [{'blob': second.json()['id']}],
            },
        )

    assert first.json()['id'] == second.json()['id']
    assert second.json()['name'] == 'notes.csv'
    assert 'secret-plan' not in fetched.headers['content-disposition']
    assert 'notes.csv' in fetched.headers['content-disposition']
    (attachment,) = turns.requests[0].prompts[0].attachments
    assert attachment.name == 'notes.csv'


@pytest.mark.parametrize(
    ('attachment', 'status', 'error'),
    [
        ({'data': 'not base64!!'}, 400, 'INVALID_ATTACHMENT'),
        ({}, 400, 'INVALID_ATTACHMENT'),
        (inline(b'\x00\x01 binary'), 415, 'UNSUPPORTED_ATTACHMENT'),
        (inline(_PNG + b'0' * (1024 * 1024)), 413, 'ATTACHMENT_TOO_LARGE'),
    ],
)
async def test_an_unusable_inline_attachment_is_refused_before_the_stream(
    session: AsyncSession,
    attachment: dict[str, object],
    status: int,
    error: str,
) -> None:
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
    ) as client:
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [attachment],
            },
        )

    assert (response.status_code, response.json()['error']) == (status, error)
    assert turns.requests == []


async def test_a_voice_note_nobody_can_hear_leaves_nothing_to_answer(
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
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': '',
                'attachments': [inline(b'OggS voice')],
            },
        )

    assert response.status_code == 400
    assert turns.requests == []


async def test_a_plain_text_request_carries_no_attachments(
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
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'hi',
            },
        )

    assert turns.requests[0].prompts[0].attachments == ()
    assert json.loads(turns.requests[0].model_dump_json())['prompts'][0]['text'] == 'hi'


async def test_a_busy_conversation_is_refused_before_its_attachments_are_read(
    session: AsyncSession,
) -> None:
    # Reading attachments may pay for transcription; reject busy chats before intake.
    turns = StreamingTurns()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        turns,
        make_redis(BusyClient()),
    ) as client:
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [{'data': 'not base64!!'}],
            },
        )

    assert (response.status_code, response.json()['error']) == (
        409,
        'CONVERSATION_BUSY',
    )
    assert turns.requests == []


async def test_a_refused_attachment_frees_the_conversation(
    session: AsyncSession,
) -> None:
    redis = FakeClient()

    async with inbound_client(
        session,
        make_config(api_key(agent='scout')),
        StreamingTurns(),
        make_redis(redis),
    ) as client:
        response = await client.post(
            '/v1/events',
            headers=bearer(),
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'c-1'},
                'text': 'x',
                'attachments': [{'data': 'not base64!!'}],
            },
        )

    assert response.status_code == 400
    assert len(redis.writes) == 1
    assert redis.writes[0][0] == 'huginn:conv:web:c-1:lock'
    assert redis.writes[0][2:] == (True, 30_000)
    assert [(script, keys) for script, keys, _ in redis.evaluated] == [
        (RELEASE, ('huginn:conv:web:c-1:lock',)),
    ]
    assert redis.evaluated[0][2] == (redis.writes[0][1],)


async def test_uploaded_and_generated_blobs_belong_to_the_asserted_user(
    session: AsyncSession,
) -> None:
    from unittest.mock import AsyncMock

    from app.contracts.channels import ChannelReplyContract, ReplyArtifact
    from app.features.agents.entities import TurnRequest

    owner = {**bearer(), 'X-Huginn-User': 'alice'}
    others = [{**bearer(), 'X-Huginn-User': 'bob'}, bearer()]
    storage = http_service(session)
    blobs = BlobService(storage.database, storage.guid, storage.clock)
    generated = await blobs.save('image/png', _PNG, kind='image', filename='chart.png')
    turns = StreamingTurns(
        artifacts=(
            ReplyArtifact(
                blob=str(generated.id),
                name='chart.png',
                mime=generated.mime,
                kind=generated.kind,
                size=generated.size,
                data=_PNG,
            ),
        ),
    )
    finished = asyncio.Event()
    handle = turns.handle

    async def answer(request: TurnRequest, reply: ChannelReplyContract) -> None:
        await handle(request, reply)
        finished.set()

    turns.handle = AsyncMock(side_effect=answer)
    async with (
        inbound_client(
            session,
            make_config(api_key(agent='scout')),
            turns,
        ) as client,
        asyncio.timeout(5),
    ):
        assert (
            await client.get(f'/v1/blobs/{generated.id}', headers=owner)
        ).status_code == 404
        file = {'file': ('source.csv', _CSV, 'text/csv')}
        uploaded = await client.post('/v1/blobs', headers=owner, files=file)
        assert uploaded.status_code == 201
        response = await client.post(
            '/v1/events',
            headers=owner,
            json={
                'respond': True,
                'target': {'channel': 'http', 'chat': 'private-files'},
                'text': 'read',
                'attachments': [{'blob': uploaded.json()['id']}],
            },
        )
        assert response.status_code == 201
        await finished.wait()
        for identifier in (uploaded.json()['id'], str(generated.id)):
            path = f'/v1/blobs/{identifier}'
            assert (await client.get(path, headers=owner)).status_code == 200
            for outsider in others:
                assert (await client.get(path, headers=outsider)).status_code == 404
                denied = await client.post(
                    '/v1/events',
                    headers=outsider,
                    json={
                        'target': {'channel': 'http', 'chat': 'private-files'},
                        'text': 'read',
                        'attachments': [{'blob': identifier}],
                    },
                )
                assert denied.status_code == 404
        machine = await client.post('/v1/blobs', headers=bearer(), files=file)
        assert machine.status_code == 201
        path = '/v1/blobs/' + machine.json()['id']
        assert (await client.get(path, headers=bearer())).status_code == 200
        assert (await client.get(path, headers=others[0])).status_code == 404
