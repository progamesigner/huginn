from itertools import product

import pytest

from app.features.agents.contracts import ToolIdentity
from app.features.permissions.entities import (
    Absent,
    LastValid,
    Policy,
    Rule,
    Unavailable,
    Valid,
    matches,
    merge,
    strictness,
)

_PATTERNS = (
    '*',
    'fetch',
    'bro*',
    'mcp__*',
    'mcp__mail__*',
    'mcp__mail__send',
    'mcp__m*__read',
    'send',
)
_IDENTITIES = (
    ToolIdentity(None, 'fetch'),
    ToolIdentity(None, 'browser'),
    ToolIdentity(None, 'send'),
    ToolIdentity('mail', 'send'),
    ToolIdentity('mail', 'read'),
    ToolIdentity('other', 'fetch'),
)
_ACTIONS = ('allow', 'ask', 'deny')


def _layers(length: int) -> list[tuple[Rule, ...]]:
    rules = [Rule(tool=p, action=a) for p in _PATTERNS for a in _ACTIONS]
    return [
        layer for size in range(length + 1) for layer in product(rules, repeat=size)
    ]


def test_merging_a_document_never_loosens_the_ceiling() -> None:
    documents = (
        Absent(),
        Unavailable(),
        LastValid(rules=(Rule(tool='*', action='allow'),)),
        *(Valid(rules=layer) for layer in _layers(1)),
    )
    deny_all = Valid(rules=(Rule(tool='*', action='deny'),))
    for rules, document in product(_layers(2), documents):
        ceiling = Policy(ceiling=rules, safe=('fetch',))
        one = merge(ceiling, document)
        assert (one.ceiling, one.safe) == (ceiling.ceiling, ceiling.safe)
        for identity in _IDENTITIES:
            merged = strictness(one.decide(identity))
            assert merged >= strictness(ceiling.decide(identity))
            # NOTE: a second document tightens again and never undoes the first
            for second in (Absent(), Unavailable(), deny_all):
                assert strictness(merge(one, second).decide(identity)) >= merged


def test_no_rules_allow_every_tool() -> None:
    assert {Policy().decide(identity) for identity in _IDENTITIES} == {'allow'}


def test_the_first_matching_rule_of_a_layer_wins() -> None:
    policy = Policy(
        ceiling=(Rule(tool='fetch', action='ask'), Rule(tool='*', action='deny')),
    )

    assert policy.decide(ToolIdentity(None, 'fetch')) == 'ask'
    assert policy.decide(ToolIdentity(None, 'send')) == 'deny'


@pytest.mark.parametrize(
    ('pattern', 'identity', 'expected'),
    [
        ('send', ToolIdentity('mail', 'send'), False),
        ('mcp__mail__send', ToolIdentity(None, 'mcp__mail__send'), False),
        ('mcp__mail', ToolIdentity('mail', 'send'), True),
        ('mcp__a__b__c', ToolIdentity('a', 'b__c'), True),
        ('mcp__a__b__c', ToolIdentity('a__b', 'c'), False),
        ('fetc[h]', ToolIdentity(None, 'fetch'), False),
        ('fetc?', ToolIdentity(None, 'fetch'), False),
    ],
)
def test_server_and_tool_are_matched_apart(
    pattern: str,
    identity: ToolIdentity,
    expected: bool,
) -> None:
    assert matches(pattern, identity) is expected
