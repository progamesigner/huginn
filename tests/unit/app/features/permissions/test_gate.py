import json
from collections.abc import Sequence
from typing import Literal, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import ToolCall
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.permissions.card import render
from app.features.permissions.changes import ConfigChange
from app.features.permissions.entities import Policy, Rule
from app.features.permissions.services import PermissionGate, ServerInfo, policy
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_tool_assembly import EchoTool


def _call(account: str | None, arguments: str = '{"text": "hi"}') -> ToolCall:
    scope = TurnScope(
        actor='user:1',
        agent='scout',
        channel='tg',
        chat='1',
        account=account,
    )
    return ToolCall('echo', EchoTool(), arguments, scope)


def _gate(
    interactions: AsyncMock | None,
    approvals: AsyncMock | None,
) -> PermissionGate:
    return PermissionGate(
        lambda: Policy(ceiling=(Rule(tool='echo', action='ask'),)),
        lambda: cast(InteractionServiceContract | None, interactions),
        lambda: cast(ApprovalServiceContract | None, approvals),
        lambda _: ServerInfo(),
        logger=make_logger(),
    )


@pytest.mark.parametrize('account', [None, 'account-1', uuid4().hex.upper()])
async def test_ask_without_a_clear_account_is_a_denial(account: str | None) -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    approvals = AsyncMock(spec=ApprovalServiceContract)

    with pytest.raises(ToolRefusedError, match='no single linked account'):
        await _gate(interactions, approvals).admit(_call(account))

    interactions.create.assert_not_awaited()


async def test_ask_without_interactions_is_a_denial() -> None:
    with pytest.raises(ToolRefusedError, match='unavailable'):
        await _gate(None, None).admit(_call(str(uuid4())))


@pytest.mark.parametrize('arguments', ['[1]', '{"n": NaN}', 'not json'])
async def test_ask_refuses_arguments_it_cannot_bind(arguments: str) -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    approvals = AsyncMock(spec=ApprovalServiceContract)

    with pytest.raises(ToolRefusedError, match='JSON object'):
        await _gate(interactions, approvals).admit(_call(str(uuid4()), arguments))

    interactions.create.assert_not_awaited()


async def test_ask_never_cuts_arguments_to_fit_the_card() -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False

    with pytest.raises(ToolRefusedError, match='too long'):
        await _gate(interactions, approvals).admit(
            _call(str(uuid4()), json.dumps({'text': 'x' * 4000})),
        )

    interactions.create.assert_not_awaited()


def test_a_config_without_the_section_has_no_rules() -> None:
    assert policy(HuginnConfig({})) == Policy()


async def test_a_loosening_change_without_an_account_is_denied() -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    change = ConfigChange(
        kind='mcp',
        document='mcp.yaml',
        old_version='v1',
        old={},
        new={'a': {'url': 'https://a.example'}},
    )

    with pytest.raises(ToolRefusedError, match='no single linked account'):
        await _gate(interactions, approvals).admit_change(
            change,
            'v1',
            _call(None).scope,
        )

    interactions.create.assert_not_awaited()


async def _card(
    change: ConfigChange,
    gate: PermissionGate,
    interactions: AsyncMock,
) -> str:
    with pytest.raises(ToolRefusedError, match='has not run'):
        await gate.admit_change(change, 'v1', _call(str(uuid4())).scope)
    return str(interactions.create.call_args.args[2].prompt)


def _rules_change(
    old: Sequence[tuple[str, str]],
    new: Sequence[tuple[str, str]],
) -> ConfigChange:
    return ConfigChange(
        kind='permissions',
        document='permissions.yaml',
        old_version='v1',
        old={'rules': [{'tool': t, 'action': a} for t, a in old]},
        new={'rules': [{'tool': t, 'action': a} for t, a in new]},
    )


async def _diff(old: Sequence[tuple[str, str]], new: Sequence[tuple[str, str]]) -> str:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.return_value = (None, True)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    card = await _card(
        _rules_change(old, new),
        _gate(interactions, approvals),
        interactions,
    )
    return card.partition('Rules:\n')[2].removesuffix('\n```')


@pytest.mark.parametrize(
    ('name', 'shown'),
    [
        ('mcp__mail__s\u0435nd', 'mcp__mail__s\\u0435nd'),
        ('mcp__mail__send ', 'mcp__mail__send\\u0020'),
        ('mcp__mail__s\\u0435nd', 'mcp__mail__s\\u005cu0435nd'),
    ],
)
async def test_the_card_tells_a_look_alike_rule_from_the_one_it_replaces(
    name: str,
    shown: str,
) -> None:
    kept = ('mcp__mail__*', 'allow')

    body = await _diff(
        [('mcp__mail__send', 'deny'), kept],
        [(name, 'deny'), kept],
    )

    assert body.splitlines() == [
        '1 removed, 1 added, 1 unchanged',
        '- deny mcp__mail__send',
        f'+ deny {shown}',
        '  allow mcp__mail__*',
    ]


async def test_the_card_shows_a_moved_rule_at_both_places() -> None:
    stop, go = ('mcp__mail__send', 'deny'), ('mcp__mail__*', 'allow')

    lines = (await _diff([stop, go], [go, stop])).splitlines()

    assert lines[0] == '1 removed, 1 added, 1 unchanged'
    assert sorted(line[:2] for line in lines[1:]) == ['  ', '+ ', '- ']
    moved = [line[2:] for line in lines[1:] if line[0] != ' ']
    assert moved[0] == moved[1]


async def test_a_change_among_sixty_rules_fits_on_the_card() -> None:
    old = [(f'mcp__server__tool_name_{n:02}', 'deny') for n in range(60)]

    lines = (await _diff(old, old[:30] + old[31:])).splitlines()

    assert lines[0] == '1 removed, 0 added, 59 unchanged'
    assert len(lines) == 61


async def test_a_change_too_long_to_show_says_it_can_be_made_by_hand() -> None:
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    gate = _gate(AsyncMock(spec=InteractionServiceContract), approvals)
    old = [('a' * 190 + str(n), 'deny') for n in range(30)]

    with pytest.raises(ToolRefusedError, match='by hand'):
        await gate.admit_change(
            _rules_change(old, old[1:]),
            'v1',
            _call(str(uuid4())).scope,
        )


@pytest.mark.parametrize(
    'char',
    [
        '\U000e0100',
        '\U000e01ef',
        '\u034f',
        '\u115f',
        '\u17b4',
        '\u2800',
        '\u3164',
        '\ufe0f',
        '\u00a0',
        '\u3000',
        '\ue000',
        '\U000e0fff',
        '\u0378',
    ],
)
def test_the_card_spells_out_every_invisible_character(char: str) -> None:
    card = render((('Tool', f'a{char}'),), 'Arguments', {'text': f'hi{char} 中文 🎉'})

    assert card is not None
    assert char not in card
    assert '中文 🎉' in card


async def test_the_card_of_a_hook_change_says_what_the_hook_receives() -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.return_value = (None, True)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    gate = _gate(interactions, approvals)
    gate.disclosure = lambda: 'the event and tool name only'
    change = ConfigChange(
        kind='hooks',
        document='hooks.yaml',
        old_version='v1',
        old={},
        new={'a': {'kind': 'mcp'}},
    )

    card = await _card(change, gate, interactions)

    assert 'Hooks receive: the event and tool name only' in card


@pytest.mark.parametrize(('action', 'queries'), [('deny', 0), ('ask', 1)])
async def test_open_cards_are_looked_up_only_when_a_rule_can_ask(
    action: Literal['deny', 'ask'],
    queries: int,
) -> None:
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.opened.return_value = False
    gate = PermissionGate(
        lambda: Policy(ceiling=(Rule(tool='mail', action=action),)),
        lambda: None,
        lambda: approvals,
        lambda _: ServerInfo(),
        logger=make_logger(),
    )
    call = _call(str(uuid4()))
    scope = call.scope.model_copy(update={'run_id': uuid4()})

    await gate.admit(ToolCall('fetch', call.tool, '{}', scope))

    assert approvals.opened.await_count == queries


async def test_the_card_remembers_everyone_in_the_turn() -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.return_value = (None, True)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    call = _call(str(uuid4()))
    scope = call.scope.model_copy(update={'participants': ('a', 'b')})

    with pytest.raises(ToolRefusedError, match='has not run'):
        await _gate(interactions, approvals).admit(
            ToolCall(call.name, call.tool, call.arguments, scope),
        )

    assert interactions.create.call_args.args[2].participants == ('a', 'b')
