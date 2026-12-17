from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.core.cursors import Cursor
from app.core.exceptions import InvalidRequestError
from app.core.targets import resolve_target
from app.features.conversations.events import EVENT_KINDS, Event
from app.features.messages.conversation_schemas import event_view


def test_cursor_is_bound_to_resource_filters_and_scope() -> None:
    cursor = Cursor('events', {'conversation': str(uuid4()), 'key': 'a'})
    token = cursor.encode(17)
    assert cursor.decode(token) == 17
    with pytest.raises(InvalidRequestError):
        Cursor('events', {'conversation': 'another', 'key': 'a'}).decode(token)
    with pytest.raises(InvalidRequestError):
        Cursor('runs', cursor.scope).decode(token)
    for invalid in ('!', token + '!', 'a' * 2049):
        with pytest.raises(InvalidRequestError):
            cursor.decode(invalid)


def test_public_event_projection_masks_sensitive_data_and_internal_metadata() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    event = Event(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='message',
        author='service',
        api_key='weather',
        occurred_at=now,
        created_at=now,
        body={
            'text': 'secret',
            'sensitive': True,
            'owner': {'token': 'secret'},
            'delivery': {'token': 'secret'},
            'attachments': [{'token': 'secret'}],
        },
    )
    result = event_view(event).model_dump(mode='json')
    assert result['content'] == {'sensitive': True}
    assert 'secret' not in str(result)
    assert result['occurred_at'] == '2026-01-01T00:00:00Z'
    notice = event.model_copy(
        update={
            'kind': 'notice',
            'author': 'system',
            'api_key': None,
            'body': {
                'code': 'run_finished',
                'params': {'kind': 'work'},
                'delivery': {'secret': True},
            },
        },
    )
    assert event_view(notice).content == {
        'code': 'run_finished',
        'params': {'kind': 'work'},
    }


def test_http_wire_targets_never_accept_internal_channels() -> None:
    client = ApiClient(key='web', agents=frozenset({'scout'}), asserted_user='alice')
    target = resolve_target(client, 'http', 'thread', frozenset({'telegram'}))
    assert target.channel.startswith('http:3:web:user:')
    assert target.public_channel == 'http'
    for channel in ('other_key', target.channel, 'http:5:other:user:any'):
        with pytest.raises(Exception, match='target'):
            resolve_target(client, channel, 'thread', frozenset({'telegram'}))
    bound = ApiClient(
        key='push',
        agents=frozenset(),
        messages=ApiMessageTarget('telegram', '42'),
    )
    assert resolve_target(bound, None, None, frozenset({'telegram'})).chat == '42'
    with pytest.raises(Exception, match='target'):
        resolve_target(bound, 'telegram', 'other', frozenset({'telegram'}))


def test_public_notice_uses_code_specific_parameter_allowlist() -> None:
    now = datetime.now(UTC)
    event = Event(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='notice',
        author='system',
        occurred_at=now,
        created_at=now,
        body={
            'code': 'command.invite_issued',
            'params': {
                'target': 'telegram',
                'expires_at': '2026-12-18T00:00:00Z',
                'code': 'one-time-secret',
                'future_secret': 'one-time-secret',
            },
            'text': 'one-time-secret',
        },
    )
    content = event_view(event).content
    assert content == {
        'code': 'command.invite_issued',
        'params': {'target': 'telegram', 'expires_at': '2026-12-18T00:00:00Z'},
    }
    assert 'one-time-secret' not in str(content)
    assert event_view(event.model_copy(update={'kind': 'retraction'})).content == {}


async def test_every_registered_sensitive_command_and_future_command_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.contracts.channels import InboundCommand, InboundMessage
    from app.contracts.notices import Notice
    from app.features.channels.providers import Command, CommandRegistry
    from app.features.conversations.outbox import OutboxService
    from app.providers.contributions import ChannelContributions
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager
    from tests.helpers.settings import app_with, make_settings

    container = app_with(make_settings()).build(ChannelContributions())
    try:
        registry = container.resolve(CommandRegistry)
        commands = [command for command in registry.listing() if command.sensitive]
        assert {'invite', 'register', 'iam'} <= {command.name for command in commands}
        future = Command(
            'future_secret',
            'private command',
            AsyncMock(),
            sensitive=True,
        )
        registry = CommandRegistry((*registry.listing(), future))
        repository = MagicMock()
        segment = uuid4()
        repository.get_or_create = AsyncMock(
            return_value=SimpleNamespace(event_conversation_id=segment),
        )
        repository.events.append = AsyncMock(
            side_effect=lambda *args: [SimpleNamespace(id=uuid4())],
        )
        delivery = MagicMock()
        delivery.lookup = AsyncMock(return_value=None)
        delivery.received = AsyncMock(return_value=SimpleNamespace(event_id=uuid4()))
        monkeypatch.setattr(
            'app.features.conversations.outbox.ConversationRepository',
            MagicMock(return_value=repository),
        )
        monkeypatch.setattr(
            'app.features.conversations.outbox.DeliveryRepository',
            MagicMock(return_value=delivery),
        )
        session = MagicMock()
        session.get = AsyncMock(return_value=None)
        database = MagicMock()
        database.transaction.return_value.__aenter__ = AsyncMock(return_value=session)
        database.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
        outbox = OutboxService(
            database,
            GUIDManager(),
            ClockManager(),
            privacy=lambda: registry,
        )
        now = datetime.now(UTC)
        for command in registry.listing():
            if not command.sensitive:
                continue
            for suffix in ('', '@huginn'):
                text = f'/{command.name}{suffix} one-time-secret'
                event = Event(
                    id=uuid4(),
                    conversation_id=uuid4(),
                    seq=1,
                    kind='message',
                    author='user',
                    actor_external_id='alice',
                    occurred_at=now,
                    created_at=now,
                    body={'text': text, 'non_replay': True},
                )
                assert event_view(event, privacy=registry).content == {
                    'sensitive': True,
                }, command.name
                assert (
                    'one-time-secret'
                    not in event_view(event, privacy=registry).model_dump_json()
                )
                alternate = event.model_copy(
                    update={'body': {'text': 'template', 'display_text': text}},
                )
                assert event_view(alternate, privacy=registry).content == {
                    'sensitive': True,
                }
                source = InboundMessage(
                    channel='web',
                    chat='thread',
                    id=uuid4().hex,
                    event='event',
                    kind='http',
                    user='alice',
                    text='one-time-secret',
                    command=InboundCommand(name=command.name, args='one-time-secret'),
                )
                await outbox.publish(
                    'web',
                    'thread',
                    Notice(code='command.welcome'),
                    source=source,
                )
                written = repository.events.append.await_args_list[-2].args[1][0]
                assert written.body['sensitive'] is True, command.name
                assert 'one-time-secret' not in str(written.body), command.name

    finally:
        await container.dispose()


def test_http_times_normalize_non_utc_offsets() -> None:
    from datetime import timedelta, timezone

    stamp = datetime(2026, 12, 17, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    event = Event(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='message',
        author='system',
        body={'text': 'hi'},
        occurred_at=stamp,
        created_at=stamp,
    )
    assert (
        event_view(event).model_dump(mode='json')['occurred_at']
        == '2026-12-17T04:00:00Z'
    )


@pytest.mark.parametrize('kind', EVENT_KINDS)
def test_every_event_kind_drops_unapproved_fields(kind: str) -> None:
    now = datetime.now(UTC)
    event = Event(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind=kind,
        author='system',
        target_id=uuid4() if kind in ('revision', 'retraction', 'reaction') else None,
        occurred_at=now,
        created_at=now,
        body={
            'text': 'safe',
            'display_text': 'safe display',
            'code': 'command.invite_issued',
            'params': {'code': 'secret', 'unknown': 'secret'},
            'owner': {'content': 'secret'},
            'delivery': {'token': 'secret'},
            'args': {'token': 'secret'},
            'result': 'secret',
            'token': 'secret',
            'unapproved_future_field': 'secret',
        },
    )
    assert 'secret' not in str(event_view(event).content), kind
    if kind in ('reaction', 'retraction', 'tool_call', 'tool_result'):
        assert 'text' not in event_view(event).content
