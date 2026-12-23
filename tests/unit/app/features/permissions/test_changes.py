import hashlib
import time
from collections.abc import Iterator, Sequence
from itertools import combinations_with_replacement, count, product

import pytest
from pydantic import JsonValue

from app.features.agents.contracts import ToolIdentity
from app.features.permissions.changes import ConfigKind, classify
from app.features.permissions.entities import Policy, Rule, strictness

_PATTERNS = (
    '*',
    'a',
    'a*',
    '*b',
    'ab',
    'mcp__*',
    'mcp__a__*',
    'mcp__*__b',
    'mcp__a*__a*',
)
_ACTIONS = ('allow', 'ask', 'deny')
_NAMES = tuple(
    ''.join(letters) for size in (1, 2, 3) for letters in product('ab', repeat=size)
)
# NOTE: a built-in can answer to its own name and to the one huginn.yaml gave it
_CALLS = (
    *(
        (ToolIdentity(None, a), ToolIdentity(None, b))
        for a, b in combinations_with_replacement(_NAMES, 2)
    ),
    *((ToolIdentity(s, t),) for s, t in product(_NAMES[:6], _NAMES[:6])),
)


def _document(rules: Sequence[Rule]) -> dict[str, JsonValue]:
    return {'rules': [rule.model_dump() for rule in rules]}


def _numbers(seed: str) -> Iterator[int]:
    """A repeatable stream, so a failure names the same case every run."""
    for block in count():
        digest = hashlib.sha256(f'{seed}:{block}'.encode()).digest()
        yield from (int.from_bytes(digest[i : i + 4]) for i in range(0, 32, 4))


def test_a_change_that_tightens_never_loosens_any_call() -> None:
    numbers = _numbers('20261223')

    def below(limit: int) -> int:
        return next(numbers) % limit

    rules = [Rule(tool=p, action=a) for p in _PATTERNS for a in _ACTIONS]
    tightened = 0
    for _ in range(6000):
        old = [rules[below(len(rules))] for _ in range(below(4))]
        new = list(old)
        # NOTE: mostly small edits of `old`, so that many changes do tighten
        for _ in range(1 + below(3)):
            match below(5):
                case 0 | 1:
                    new.insert(below(len(new) + 1), rules[below(len(rules))])
                case 2 if new:
                    index = below(len(new))
                    action = _ACTIONS[below(3)]
                    new[index] = Rule(tool=new[index].tool, action=action)
                case 3 if new:
                    del new[below(len(new))]
                case _:
                    new.reverse()
        if (
            classify(_document(old), _document(new), 'permissions').verdict
            != 'tightens'
        ):
            continue
        tightened += 1
        before, after = Policy(ceiling=tuple(old)), Policy(ceiling=tuple(new))
        for call in _CALLS:
            assert strictness(after.decide(*call)) >= strictness(before.decide(*call))
    assert tightened > 500


@pytest.mark.parametrize('stem', ['f', 'mcp__mail__s'])
def test_a_control_character_cannot_hide_a_loosening(stem: str) -> None:
    old = _rules(('*', 'deny'))
    new = _rules(
        (stem, 'deny'),
        (f'{stem}\0*', 'deny'),
        (f'{stem}{stem[-1]}*', 'deny'),
        (f'{stem}*', 'allow'),
        ('*', 'deny'),
    )

    assert classify(old, new, 'permissions').verdict == 'needs_approval'


def test_a_large_document_is_refused_quickly() -> None:
    glob = '*' + ''.join(chr(0x4E00 + index) for index in range(40)) + '*'
    new = _rules(*((f'{glob}{index}', 'deny') for index in range(30)))
    started = time.monotonic()

    classify({}, new, 'permissions')
    classify({}, _rules(*(('a', 'deny') for _ in range(101))), 'permissions')

    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize(
    'rules',
    [[('a\n', 'deny')], [('a' * 201, 'deny')], [('a', 'deny')] * 101],
)
def test_a_rule_out_of_bounds_needs_approval(rules: list[tuple[str, str]]) -> None:
    assert classify({}, _rules(*rules), 'permissions').verdict == 'needs_approval'


def _rules(*pairs: tuple[str, str]) -> JsonValue:
    return {'rules': [{'tool': tool, 'action': action} for tool, action in pairs]}


@pytest.mark.parametrize(
    ('old', 'new', 'verdict'),
    [
        ({}, _rules(('fetch', 'ask')), 'tightens'),
        (_rules(('fetch', 'ask')), _rules(('fetch', 'deny')), 'tightens'),
        (_rules(('fetch', 'deny')), _rules(('fetch', 'ask')), 'needs_approval'),
        (_rules(('fetch', 'ask')), {}, 'needs_approval'),
        # NOTE: shadowed, so without effect, yet removing a stop rule is loosening
        (
            _rules(('*', 'deny'), ('fetch', 'deny')),
            _rules(('*', 'deny')),
            'needs_approval',
        ),
        # NOTE: harmless, yet only in-place upgrades and inserted stop rules pass
        (
            _rules(('mcp__a__x', 'deny'), ('mcp__b__y', 'ask')),
            _rules(('mcp__b__y', 'ask'), ('mcp__a__x', 'deny')),
            'needs_approval',
        ),
        (_rules(('a', 'allow')), _rules(('a', 'deny'), ('a', 'allow')), 'tightens'),
        (_rules(('a', 'allow')), _rules(('a', 'deny')), 'tightens'),
        (_rules(('a', 'deny')), _rules(('b', 'ask'), ('a', 'deny')), 'needs_approval'),
        (_rules(('a', 'deny')), _rules(('a', 'deny'), ('b', 'ask')), 'tightens'),
        ({}, _rules(('a', 'allow')), 'needs_approval'),
        # NOTE: one built-in may answer to both names
        (
            _rules(('a', 'deny'), ('b', 'ask')),
            _rules(('b', 'ask'), ('a', 'deny')),
            'needs_approval',
        ),
        (
            _rules(('*', 'deny'), ('a', 'allow')),
            _rules(('a', 'allow'), ('*', 'deny')),
            'needs_approval',
        ),
        (None, {}, 'needs_approval'),
        ({}, None, 'needs_approval'),
        ('not a mapping', {}, 'needs_approval'),
        ({}, {'rules': [], 'safe': ['fetch']}, 'needs_approval'),
    ],
)
def test_permission_changes_are_judged_by_effect(
    old: JsonValue,
    new: JsonValue,
    verdict: str,
) -> None:
    assert classify(old, new, 'permissions').verdict == verdict


@pytest.mark.parametrize(
    ('old', 'new', 'kind', 'verdict'),
    [
        ({}, {'a': {'url': 'x'}}, 'mcp', 'needs_approval'),
        ({'a': {'url': 'x'}}, {'a': {'url': 'y'}}, 'mcp', 'needs_approval'),
        ({'a': {'url': 'x'}}, {}, 'mcp', 'tightens'),
        ({}, {'a': {'kind': 'http'}}, 'hooks', 'needs_approval'),
        ({'a': {'event': 'after_reply'}}, {}, 'hooks', 'tightens'),
        ({'a': {'kind': 'http'}}, {}, 'hooks', 'tightens'),
        ({'a': {'event': 'before_tool'}}, {}, 'hooks', 'needs_approval'),
        (
            {'a': {'event': 'before_tool', 'on_error': 'continue'}},
            {},
            'hooks',
            'needs_approval',
        ),
        ({'a': {'ref': 'b'}}, {}, 'hooks', 'needs_approval'),
        ({'a': {'event': 'new'}}, {}, 'hooks', 'needs_approval'),
        ({'a': 'x'}, {}, 'hooks', 'needs_approval'),
        (None, {}, 'mcp', 'needs_approval'),
    ],
)
def test_hook_and_server_changes(
    old: JsonValue,
    new: JsonValue,
    kind: ConfigKind,
    verdict: str,
) -> None:
    assert classify(old, new, kind).verdict == verdict


def test_the_changes_are_listed_exactly() -> None:
    result = classify(
        {'a': {'url': 'x'}, 'b': {'url': 'y'}, 'c': {'url': 'z'}},
        {'b': {'url': 'y'}, 'c': {'url': 'w'}, 'd': {'url': 'v'}},
        'mcp',
    )

    assert [(c.op, c.item, c.before, c.after) for c in result.changes] == [
        ('removed', 'a', {'url': 'x'}, None),
        ('changed', 'c', {'url': 'z'}, {'url': 'w'}),
        ('added', 'd', None, {'url': 'v'}),
    ]
