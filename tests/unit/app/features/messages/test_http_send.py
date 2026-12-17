import json
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from app.contracts.channels import ReplyArtifact
from app.core.config.registry import HuginnConfig
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    AgentConfig,
    AgentConfigList,
    DefaultsConfig,
)
from app.features.auth.config import API_KEYS, ApiKeyConfig, ApiKeyConfigList
from app.features.blobs.config import BLOBS, BlobsConfig
from app.features.channels.config import TRANSCRIPTION, TranscriptionConfig
from app.features.messages.blobs import disposition
from app.features.messages.event_reply import RunStreamReply
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.http_api import (
    _CREDENTIAL,
    api_key,
    blob_client,
    make_config,
)

_CHART = b'\x89PNG chart bytes'
_OTHER = 'other-key'


async def produced(blobs: MemoryBlobs, name: str = 'chart.png') -> ReplyArtifact:
    blob = await blobs.save('image/png', _CHART, kind='image', filename=name)
    return ReplyArtifact(
        blob=str(blob.id),
        kind='image',
        mime='image/png',
        size=len(_CHART),
        data=_CHART,
        name=name,
    )


def two_keys() -> HuginnConfig:
    return HuginnConfig(
        sections={
            AGENTS.key: AgentConfigList(
                {'scout': AgentConfig(description='research', instructions='scout')},
            ),
            API_KEYS.key: ApiKeyConfigList(
                {
                    'web': api_key(agent='scout'),
                    'other': ApiKeyConfig(
                        token=SecretStr(_OTHER),
                        agents=('scout',),
                        agent='scout',
                    ),
                },
            ),
            DEFAULTS.key: DefaultsConfig(model='openai/gpt-5-mini'),
            BLOBS.key: BlobsConfig(),
            TRANSCRIPTION.key: TranscriptionConfig(),
        },
    )


def bearer(token: str = _CREDENTIAL) -> dict[str, str]:
    return {'Authorization': f'Bearer {token}'}


async def test_a_produced_file_is_announced_without_its_bytes() -> None:
    blobs = MemoryBlobs()
    artifact = await produced(blobs)
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'web', blobs=blobs, grant_owner='web')
    await reply.on_routed('scout')
    await reply.on_text('here')
    await reply.on_artifact(artifact)
    await reply.finish()
    frames = [call.args[2][0] for call in stream.append.call_args_list]
    assert [frame.event for frame in frames] == [
        'routed',
        'delta',
        'attachment',
        'done',
    ]
    assert frames[2].data == {
        'blob': artifact.blob,
        'kind': 'image',
        'mime': 'image/png',
        'size': len(_CHART),
        'url': f'/v1/blobs/{artifact.blob}',
        'name': 'chart.png',
    }
    assert _CHART.decode(errors='replace') not in json.dumps(
        [frame.model_dump() for frame in frames],
    )


async def test_a_failed_grant_replaces_the_link_with_a_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blobs = MemoryBlobs()
    artifact = await produced(blobs)
    grant = AsyncMock(side_effect=RuntimeError('grant failed'))
    monkeypatch.setattr(blobs, 'grant', grant)
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'web', blobs=blobs, grant_owner='web')
    await reply.on_text('here')
    await reply.on_artifact(artifact)
    await reply.finish()
    grant.assert_awaited_once_with(UUID(artifact.blob), 'web', filename='chart.png')
    frames = [call.args[2][0] for call in stream.append.call_args_list]
    assert [frame.event for frame in frames] == ['delta', 'notice', 'done']
    assert frames[0].data == {'text': 'here'}
    assert frames[1].data == {'code': 'attachment_unavailable', 'params': {}}
    assert artifact.blob not in json.dumps([frame.model_dump() for frame in frames])


async def test_the_announced_url_serves_the_bytes_to_the_same_key() -> None:
    blobs = MemoryBlobs()
    artifact = await produced(blobs)
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'web', blobs=blobs, grant_owner='web')
    await reply.on_artifact(artifact)

    async with blob_client(two_keys(), blobs=blobs) as client:
        fetched = await client.get(f'/v1/blobs/{artifact.blob}', headers=bearer())
        stranger = await client.get(
            f'/v1/blobs/{artifact.blob}',
            headers=bearer(_OTHER),
        )

    assert fetched.status_code == 200
    assert fetched.content == _CHART
    assert fetched.headers['content-type'] == 'image/png'
    assert fetched.headers['content-disposition'] == (
        'attachment; filename="chart.png"; filename*=UTF-8\'\'chart.png'
    )
    # NOTE: 404 rather than 403, so a guessed id never learns that it exists
    assert stranger.status_code == 404
    assert stranger.json()['error'] == 'BLOB_NOT_FOUND'


async def test_a_blob_nobody_granted_or_a_malformed_id_is_not_found() -> None:
    blobs = MemoryBlobs()
    artifact = await produced(blobs)

    async with blob_client(
        make_config(api_key(agent='scout')),
        blobs=blobs,
    ) as client:
        ungranted = await client.get(f'/v1/blobs/{artifact.blob}', headers=bearer())
        malformed = await client.get('/v1/blobs/not-an-id', headers=bearer())
        anonymous = await client.get(f'/v1/blobs/{artifact.blob}')

    assert ungranted.status_code == 404
    assert malformed.status_code == 404
    assert anonymous.status_code == 401


def test_a_hostile_file_name_cannot_break_out_of_its_header() -> None:
    header = disposition('../../etc/pa"ss\r\nX-Evil: 1.png')

    assert '\r' not in header
    assert '\n' not in header
    assert header.startswith('attachment; filename="')
    plain = header.split('filename="')[1].split('"')[0]
    assert '/' not in plain
    assert '"' not in plain


def test_a_nameless_or_unicode_file_name_still_downloads() -> None:
    assert disposition(None) == (
        'attachment; filename="download"; filename*=UTF-8\'\'download'
    )
    assert disposition('報表.xlsx') == (
        'attachment; filename="download.xlsx"; filename*=UTF-8\'\'%E5%A0%B1%E8%A1%A8.xlsx'
    )
