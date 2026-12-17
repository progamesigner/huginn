from base64 import b64encode
from collections.abc import AsyncIterator

import pytest

from app.features.messages import blobs as handlers
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.http_api import api_key, blob_client, make_config

from .test_http_send import bearer

_PNG = b'\x89PNG\r\n\x1a\n not really a png'
_CSV = b'name,qty\napple,3\n'


def inline(data: bytes, **extra: object) -> dict[str, object]:
    return {'data': b64encode(data).decode(), **extra}


async def test_an_upload_is_typed_by_its_bytes_not_its_label() -> None:
    blobs = MemoryBlobs()

    async with blob_client(
        make_config(api_key(agent='scout')),
        blobs=blobs,
    ) as client:
        response = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'file': ('photo.txt', _PNG, 'text/plain')},
        )

    assert response.status_code == 201
    body = response.json()
    assert (body['kind'], body['mime'], body['size'], body['name']) == (
        'image',
        'image/png',
        len(_PNG),
        'photo.txt',
    )
    stored = next(iter(blobs.blobs.values()))
    assert str(stored.id) == body['id']
    assert blobs.ttls[stored.id] is not None
    assert (stored.id, 'web') in blobs.grants


async def test_an_upload_of_a_type_nothing_reads_is_refused() -> None:
    async with blob_client(
        make_config(api_key(agent='scout')),
    ) as client:
        response = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'file': ('archive.zip', b'PK\x03\x04 zipped', 'application/zip')},
        )

    assert response.status_code == 415
    assert response.json()['error'] == 'UNSUPPORTED_ATTACHMENT'


async def test_an_upload_over_the_limit_is_refused_by_its_declared_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handlers, '_UPLOAD_LIMIT', 64)
    blobs = MemoryBlobs()

    async with blob_client(
        make_config(api_key(agent='scout')),
        blobs=blobs,
    ) as client:
        response = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'file': ('big.png', _PNG * 10, 'image/png')},
        )

    assert response.status_code == 413
    assert response.json()['error'] == 'ATTACHMENT_TOO_LARGE'
    assert blobs.blobs == {}


async def test_an_upload_over_the_limit_is_cut_off_without_a_declared_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handlers, '_UPLOAD_LIMIT', 64)
    blobs = MemoryBlobs()
    sent = 0
    boundary = 'huginn'
    head = (
        f'--{boundary}\r\n'
        'Content-Disposition: form-data; name="file"; filename="big.png"\r\n'
        'Content-Type: image/png\r\n\r\n'
    ).encode()

    async def chunked() -> AsyncIterator[bytes]:
        nonlocal sent
        for chunk in (head, *[_PNG] * 100, f'\r\n--{boundary}--\r\n'.encode()):
            sent += 1
            yield chunk

    async with blob_client(
        make_config(api_key(agent='scout')),
        blobs=blobs,
    ) as client:
        response = await client.post(
            '/v1/blobs',
            headers={
                **bearer(),
                'Content-Type': f'multipart/form-data; boundary={boundary}',
            },
            content=chunked(),
        )

    assert 'content-length' not in response.request.headers
    assert response.status_code == 413
    assert response.json()['error'] == 'ATTACHMENT_TOO_LARGE'
    assert sent < 10
    assert blobs.blobs == {}


async def test_an_upload_without_a_file_field_is_a_bad_request() -> None:
    async with blob_client(
        make_config(api_key(agent='scout')),
    ) as client:
        response = await client.post(
            '/v1/blobs',
            headers=bearer(),
            files={'other': ('x.png', _PNG, 'image/png')},
        )

    assert response.status_code == 400
    assert response.json()['error'] == 'INVALID_ATTACHMENT'
