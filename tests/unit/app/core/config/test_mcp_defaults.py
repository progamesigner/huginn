from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from app.core.config.compression import compress_defaults
from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.upgrade import verify_equivalence
from app.features.agents.config import AGENTS
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_upgrade import document, upgrade_config


def current_document() -> dict[str, Any]:
    data = dict[str, Any](version=2, **document())
    data['defaults'] = {'model': 'p/chat'}
    data['mcp_servers'] = {
        'notes': {
            'transport': 'http',
            'url': 'https://notes.test',
            'allow': ['recall', 'search'],
            'delegate': ['recall'],
            'inject': {'tenant': 'shared', 'region': 'tw'},
            'bind': {'user': 'handle'},
        },
    }
    data['agents']['a']['mcp'] = {'notes': {}}
    data['agents']['b'] = {'description': 'b', 'instructions': 'Help'}
    return data


def load(tmp_path: Path, data: dict[str, Any]) -> dict[str, Any]:
    path = tmp_path / 'current.yaml'
    path.write_text(yaml.safe_dump(data))
    return cast(
        dict[str, Any],
        load_config(path, registry()).section(AGENTS).model_dump(mode='json'),
    )


def test_server_defaults_need_an_explicit_agent_reference(tmp_path: Path) -> None:
    agents = load(tmp_path, current_document())
    assert agents['a']['mcp']['notes']['allow'] == ['recall', 'search']
    assert agents['a']['mcp']['notes']['delegate'] == ['recall']
    assert agents['b']['mcp'] == {}


@pytest.mark.parametrize(
    ('reference', 'allow', 'delegate'),
    [
        ({'allow': ['search'], 'delegate': []}, ['search'], []),
        ({'allow': [], 'delegate': []}, [], []),
        ({'delegate': ['search']}, ['recall', 'search'], ['search']),
        ({'allow': ['recall']}, ['recall'], ['recall']),
    ],
)
def test_agent_lists_replace_server_defaults(
    tmp_path: Path,
    reference: dict[str, Any],
    allow: list[str],
    delegate: list[str],
) -> None:
    data = current_document()
    data['agents']['a']['mcp']['notes'] = {
        **reference,
        'inject': {'region': 'jp'},
        'bind': {'chat': 'conversation.chat_id'},
    }
    ref = load(tmp_path, data)['a']['mcp']['notes']
    assert ref['allow'] == allow
    assert ref['delegate'] == delegate
    assert ref['inject'] == {'tenant': 'shared', 'region': 'jp'}
    assert ref['bind'] == {'user': 'handle', 'chat': 'conversation.chat_id'}


def test_delegate_is_checked_after_inheritance(tmp_path: Path) -> None:
    data = current_document()
    data['agents']['a']['mcp']['notes'] = {'allow': ['search']}
    with pytest.raises(
        ConfigError,
        match=r'agents.a.mcp.notes: .*delegate tools must be allowed',
    ):
        load(tmp_path, data)


def test_shorthand_empty_allow_clears_the_server_allowlist(tmp_path: Path) -> None:
    data = current_document()
    data['mcp_servers']['notes']['delegate'] = []
    data['agents']['a']['mcp']['notes'] = []
    assert load(tmp_path, data)['a']['mcp']['notes']['allow'] == []


def test_compression_preserves_explicit_empty_permission_overrides(
    tmp_path: Path,
) -> None:
    data = current_document()
    data['agents']['a']['mcp']['notes'] = {'allow': [], 'delegate': []}
    before = load(tmp_path, data)
    compressed = cast(dict[str, Any], compress_defaults(data, registry()))
    assert compressed['agents']['a']['mcp']['notes'] == {'allow': [], 'delegate': []}
    assert load(tmp_path, compressed) == before


def legacy_document() -> dict[str, Any]:
    data = document()
    data['mcp_servers'] = {'notes': {'transport': 'http', 'url': 'https://notes.test'}}
    data['presets'] = {
        'common': {
            'mcp': [
                {
                    'server': 'notes',
                    'allow': ['recall', 'search'],
                    'delegate': ['recall'],
                },
            ],
        },
    }
    data['agents']['a']['extends'] = 'common'
    data['agents']['b'] = {
        'description': 'b',
        'instructions': 'Help',
        'extends': 'common',
    }
    data['agents']['c'] = {'description': 'c', 'instructions': 'Help'}
    data['assets'] = {'sources': {'library': {'kind': 'mcp', 'server': 'notes'}}}
    return data


def test_upgrade_hoists_shared_permissions_and_keeps_agent_opt_in(
    tmp_path: Path,
) -> None:
    old = legacy_document()
    new = upgrade_config(old)
    server = new['mcp_servers']['notes']
    assert server['allow'] == ['recall', 'search']
    assert server['delegate'] == ['recall']
    assert new['presets']['common']['mcp']['notes'] == {}
    agents = load(tmp_path, new)
    assert agents['a']['mcp']['notes']['allow'] == ['recall', 'search']
    assert agents['b']['mcp']['notes']['delegate'] == ['recall']
    assert agents['c']['mcp'] == {}
    verify_equivalence(old, new, registry=registry())
    bad = deepcopy(new)
    bad['mcp_servers']['notes']['allow'] = ['recall']
    with pytest.raises(ConfigError, match=r'agents.a.mcp.notes.allow'):
        verify_equivalence(old, bad)


def test_hoisting_treats_allow_and_delegate_independently(tmp_path: Path) -> None:
    old = legacy_document()
    old['agents']['b']['mcp'] = [
        {'server': 'notes', 'allow': ['recall'], 'delegate': ['recall']},
    ]
    new = upgrade_config(old)
    assert 'allow' not in new['mcp_servers']['notes']
    assert new['mcp_servers']['notes']['delegate'] == ['recall']
    agents = load(tmp_path, new)
    assert agents['a']['mcp']['notes']['allow'] == ['recall', 'search']
    assert agents['b']['mcp']['notes']['allow'] == ['recall']
    assert agents['a']['mcp']['notes']['delegate'] == ['recall']
    verify_equivalence(old, new, registry=registry())


def test_one_consumer_with_no_permissions_blocks_hoisting() -> None:
    old = legacy_document()
    old['agents']['b']['mcp'] = [{'server': 'notes'}]
    new = upgrade_config(old)
    assert 'allow' not in new['mcp_servers']['notes']
    assert 'delegate' not in new['mcp_servers']['notes']
    verify_equivalence(old, new)
