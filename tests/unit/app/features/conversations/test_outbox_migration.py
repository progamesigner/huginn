from datetime import timedelta
from importlib import import_module

from tests.helpers.clock import FakeClock

_REVISION = 'migrations.default.revisions.202612170000_d0e1f2a3b410'


def test_only_active_runs_and_open_unexpired_cards_gain_missing_mappings() -> None:
    migration = import_module(_REVISION)
    now = FakeClock().now()
    for status in ('queued', 'running', 'waiting_for_input'):
        assert migration.active({'status': status}, None, now)
    for status in ('failed', 'succeeded', 'cancelled', 'expired'):
        assert not migration.active({'status': status}, None, now)
    assert migration.active(
        None,
        {'status': 'pending', 'expires_at': now + timedelta(seconds=1)},
        now,
    )
    assert not migration.active(None, {'status': 'pending', 'expires_at': now}, now)
    assert not migration.active(
        None,
        {'status': 'resolved', 'expires_at': now + timedelta(days=1)},
        now,
    )


def test_legacy_owners_resolve_by_identity_then_latest_time_and_uuid() -> None:
    from uuid import UUID

    migration = import_module(_REVISION)
    now = FakeClock().now()
    first = {
        'id': UUID(int=1),
        'created_at': now,
        'api_key': 'one',
        'interaction_ids': [UUID(int=101), UUID(int=102)],
        'deleted': True,
        'closed_label': 'Old',
        'content': {'text': 'old'},
    }
    second = first | {
        'id': UUID(int=2),
        'interaction_ids': [UUID(int=102), UUID(int=103)],
        'deleted': False,
        'closed_label': 'Tie',
    }
    newer = first | {
        'id': UUID(int=3),
        'created_at': now + timedelta(seconds=1),
        'interaction_ids': [UUID(int=103), UUID(int=104)],
        'deleted': False,
        'closed_label': 'New',
        'content': {'text': 'new'},
    }
    expected = newer | {
        'interaction_ids': [UUID(int=i) for i in range(101, 105)],
        'deleted': True,
    }
    for rows in ([first, second, newer], [newer, second, first]):
        assert migration.resolve_owner(rows) == expected
    assert newer['deleted'] is False
    assert newer['interaction_ids'] == [UUID(int=103), UUID(int=104)]
    assert migration.resolve_owner([first, second | {'api_key': 'other'}]) is None
