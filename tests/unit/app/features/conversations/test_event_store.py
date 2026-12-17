from importlib import import_module
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.features.conversations.events import EventDraft

_revision = 'migrations.default.revisions.202612170000_d0e1f2a3b410'


@pytest.mark.parametrize('kind', ['message', 'tool_call', 'tool_result', 'summary'])
def test_anonymous_user_has_a_channel_identity(kind: str) -> None:
    event = EventDraft(kind=kind, author='user', actor_external_id='telegram:42')
    assert event.actor_external_id == 'telegram:42'


@pytest.mark.parametrize(
    'data',
    [
        {'author': 'user'},
        {'author': 'user', 'actor_name': 'Alice'},
        {'author': 'agent'},
        {'author': 'service'},
        {'author': 'system', 'agent': 'scout'},
        {'author': 'system', 'kind': 'reaction'},
        {'author': 'system', 'idempotency_key': 'key'},
        {'author': 'user', 'legacy': True},
    ],
)
def test_new_events_require_honest_identity_and_references(
    data: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        EventDraft.model_validate(data)


@pytest.mark.parametrize('role', ['assistant', 'system', 'tool', 'user'])
@pytest.mark.parametrize(
    'kind',
    [
        'audio',
        'block',
        'document',
        'image',
        'summary',
        'text',
        'tool_call',
        'tool_result',
        'video',
    ],
)
def test_backfill_preserves_every_legacy_role_and_kind(role: str, kind: str) -> None:
    convert = import_module(_revision).convert_part
    event, blobs = convert(
        {'role': role, 'kind': kind, 'payload': {'text': 'hello'}},
        'scout',
        None,
        set(),
    )
    assert event['kind'] == (
        kind if kind in {'summary', 'tool_call', 'tool_result'} else 'message'
    )
    assert event['author'] == {'user': 'user', 'system': 'system'}.get(role, 'agent')
    assert event['body']['text'] == 'hello'
    assert blobs == []


def test_backfill_push_needs_exact_owner_and_extracts_blob_references() -> None:
    convert = import_module(_revision).convert_part
    blob = UUID(int=1)
    extracted = UUID(int=2)
    part = {
        'role': 'assistant',
        'kind': 'document',
        'payload': {
            'blob': str(blob),
            'extracted_blob': str(extracted),
            'text': '[Pushed by fake]',
        },
    }
    event, blobs = convert(part, 'push', None, {blob, extracted})
    assert event['author'] == 'system'
    assert 'blob' not in event['body']
    assert 'extracted_blob' not in event['body']
    assert blobs == [blob, extracted]
    event, _ = convert(part, 'push', 'weather', {blob, extracted})
    assert event['author'] == 'service'
    assert event['api_key'] == 'weather'


def test_backfill_actor_is_not_a_database_row_reference() -> None:
    convert = import_module(_revision).convert_part
    event, _ = convert(
        {'role': 'user', 'kind': 'text', 'payload': {'actor': 'telegram:42'}},
        'scout',
        None,
        set(),
    )
    assert event['actor_external_id'] == 'telegram:42'
    assert 'actor' not in event['body']
    event, _ = convert(
        {'role': 'user', 'kind': 'text', 'payload': {'actor': str(UUID(int=3))}},
        'scout',
        None,
        set(),
    )
    assert event['actor_external_id'] is None


def test_backfill_understands_anonymous_stable_key_and_deduplicates_blobs() -> None:
    convert = import_module(_revision).convert_part
    blob = UUID(int=4)
    event, blobs = convert(
        {
            'role': 'user',
            'kind': 'document',
            'blob_id': blob,
            'payload': {
                'actor': 'anonymous:8:telegram:3:bot:2:42',
                'blob': str(blob),
                'extracted_blob': str(blob),
            },
        },
        'scout',
        None,
        {blob},
    )
    assert event['actor_external_id'] == '42'
    assert blobs == [blob]
    assert event['body']['attachments'] == [
        {'purpose': 'original', 'position': 0},
        {'purpose': 'extracted', 'position': 0},
    ]


def test_backfill_rejects_unsupported_row_references() -> None:
    convert = import_module(_revision).convert_part
    with pytest.raises(ValueError, match='Unsupported legacy reference field'):
        convert(
            {
                'role': 'user',
                'kind': 'text',
                'payload': {'interaction_id': str(UUID(int=5))},
            },
            'scout',
            None,
            set(),
        )
