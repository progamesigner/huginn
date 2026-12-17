from datetime import timedelta
from importlib import import_module
from itertools import permutations
from uuid import UUID

import pytest

from tests.helpers.clock import FakeClock

resolve = import_module(
    'migrations.default.revisions.202612170000_d0e1f2a3b410',
).resolve_bindings


def test_binding_evidence_parent_and_date_fallback_are_order_independent() -> None:
    now = FakeClock().now()
    chat, ended, opened, first, child, before, equal, after, no_chat = [
        UUID(int=n) for n in range(1, 10)
    ]
    segments = [
        {'id': ended, 'chat_id': chat, 'ended_at': now},
        {'id': opened, 'chat_id': chat, 'ended_at': None},
    ]
    rows = [
        {'id': first, 'chat_id': chat, 'created_at': now + timedelta(days=1)},
        {'id': child, 'chat_id': chat, 'created_at': now, 'parent_run_id': first},
        {'id': before, 'chat_id': chat, 'created_at': now - timedelta(days=1)},
        {'id': equal, 'chat_id': chat, 'created_at': now},
        {'id': after, 'chat_id': chat, 'created_at': now + timedelta(days=1)},
        {'id': no_chat, 'chat_id': None, 'created_at': now},
    ]
    expected = {first: ended, child: ended, before: ended, equal: ended, after: opened}
    for ordering in permutations(rows):
        assert resolve(ordering, segments, {first: ended}) == expected


def test_missing_or_cyclic_parents_use_date_without_refusing_migration() -> None:
    now = FakeClock().now()
    chat, opened, first, second = [UUID(int=n) for n in range(1, 5)]
    rows = [
        {'id': first, 'chat_id': chat, 'parent_run_id': second, 'created_at': now},
        {'id': second, 'chat_id': chat, 'parent_run_id': first, 'created_at': now},
    ]
    assert resolve(rows, [{'id': opened, 'chat_id': chat, 'ended_at': None}], {}) == {
        first: opened,
        second: opened,
    }


def test_child_inherits_parent_even_when_parent_uses_date_fallback() -> None:
    now = FakeClock().now()
    chat, ended, opened, parent, child = [UUID(int=n) for n in range(1, 6)]
    rows = [
        {'id': parent, 'chat_id': chat, 'created_at': now},
        {
            'id': child,
            'chat_id': chat,
            'parent_run_id': parent,
            'created_at': now + timedelta(days=1),
        },
    ]
    segments = [
        {'id': ended, 'chat_id': chat, 'ended_at': now},
        {'id': opened, 'chat_id': chat, 'ended_at': None},
    ]
    for ordering in permutations(rows):
        assert resolve(ordering, segments, {}) == {parent: ended, child: ended}


@pytest.mark.parametrize('reverse_ids', [False, True])
def test_cycle_members_use_their_own_dates_before_descendants_inherit(
    reverse_ids: bool,
) -> None:
    now = FakeClock().now()
    chat, ended, opened, first, second, child = [UUID(int=n) for n in range(1, 7)]
    if reverse_ids:
        first, second = second, first
    rows = [
        {'id': first, 'chat_id': chat, 'parent_run_id': second, 'created_at': now},
        {
            'id': second,
            'chat_id': chat,
            'parent_run_id': first,
            'created_at': now + timedelta(days=1),
        },
        {
            'id': child,
            'chat_id': chat,
            'parent_run_id': second,
            'created_at': now - timedelta(days=1),
        },
    ]
    segments = [
        {'id': ended, 'chat_id': chat, 'ended_at': now},
        {'id': opened, 'chat_id': chat, 'ended_at': None},
    ]
    for ordering in permutations(rows):
        assert resolve(ordering, segments, {}) == {
            first: ended,
            second: opened,
            child: opened,
        }
