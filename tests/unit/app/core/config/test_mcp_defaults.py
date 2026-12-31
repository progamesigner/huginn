from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from app.core.config.exceptions import ConfigError
from app.core.config.loader import _merge_agent_dict, load_config
from app.features.agents.config import AGENTS
from tests.helpers.config import registry


def current_document() -> dict[str, Any]:
    data = dict[str, Any](
        version=2,
        providers={'p': {'adapter': 'openai', 'api_key': 'key', 'models': ['chat']}},
        defaults={'model': 'p/chat'},
        agents={'a': {'description': 'Agent', 'instructions': 'Help'}},
    )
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


@pytest.mark.parametrize('key', ['mcp', 'use', 'tools', 'assets'])
def test_agent_collections_replace_the_preset_collection(key: str) -> None:
    assert _merge_agent_dict({key: {'private': {'secret': True}}}, {key: {}}) == {
        key: {},
    }
    assert _merge_agent_dict({key: ['private']}, {key: []}) == {key: []}


@pytest.mark.parametrize('override', [{}, {'notes': {}}])
def test_agent_mcp_removes_servers_inherited_from_the_preset(
    tmp_path: Path,
    override: dict[str, Any],
) -> None:
    data = current_document()
    data['mcp_servers']['private'] = {'transport': 'http', 'url': 'https://p.test'}
    data['presets'] = {'base': {'mcp': {'private': ['secret']}}}
    data['agents']['a'].update(extends='base', mcp=override)
    assert set(load(tmp_path, data)['a']['mcp']) == set(override)
