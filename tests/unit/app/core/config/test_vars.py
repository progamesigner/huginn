from pathlib import Path
from typing import Any

import pytest
import yaml

from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.entities import TurnScope, resolve_bindings
from tests.helpers.config import registry
from tests.unit.app.core.config.test_mcp_defaults import current_document


def load(tmp_path: Path, data: dict[str, Any]) -> HuginnConfig:
    path = tmp_path / 'vars.yaml'
    path.write_text(yaml.safe_dump(data))
    return load_config(path, registry(), {'SCOPE': 'research'})


def test_vars_merge_through_presets_and_resolve_scalars(tmp_path: Path) -> None:
    data = current_document()
    data['presets'] = {
        'base': {'vars': {'agent': '${SCOPE}', 'count': 2, 'flag': True}},
        'child': {'extends': 'base', 'vars': {'count': 0, 'empty': None}},
    }
    data['agents']['a'].update(extends='child', vars={'flag': False})
    data['mcp_servers']['notes']['bind']['agent'] = 'vars.agent'
    agent = load(tmp_path, data).section(AGENTS).root['a']
    assert agent.vars == {'agent': 'research', 'count': 0, 'flag': False, 'empty': None}
    scope = TurnScope(
        agent='a',
        actor='test',
        channel='test',
        chat='test',
        vars=agent.vars,
    )
    assert (
        resolve_bindings({}, {key: f'vars.{key}' for key in agent.vars}, scope)
        == agent.vars
    )


@pytest.mark.parametrize('place', ['server', 'mcp', 'hook', 'asset', 'tool'])
def test_missing_var_names_agent_and_reference(tmp_path: Path, place: str) -> None:
    data = current_document()
    binding = {'agent': 'vars.missing'}
    if place == 'server':
        data['mcp_servers']['notes']['bind'] = binding
        path = r'mcp_servers.notes'
    elif place == 'mcp':
        data['agents']['a']['mcp']['notes']['bind'] = binding
        path = r'agents.a.mcp.notes'
    elif place == 'hook':
        data['hooks'] = {
            'context': {
                'kind': 'mcp',
                'server': 'notes',
                'tool': 'recall',
                'bind': binding,
            },
        }
        data['agents']['a']['hooks'] = ['context']
        path = r'hooks.context'
    elif place == 'asset':
        data['assets'] = {
            'sources': {'default': {'kind': 'mcp', 'server': 'notes', 'bind': binding}},
        }
        data['agents']['a']['assets'] = ['skills']
        path = r'assets.sources.default'
    else:
        data['agents']['a']['tools'] = [{'name': 'web', 'bind': binding}]
        path = r'agents.a.tools'
    with pytest.raises(
        ConfigError,
        match=rf'(?s)(?=.*agents.a)(?=.*{path})(?=.*missing)',
    ):
        load(tmp_path, data)


@pytest.mark.parametrize('value', [[], {}, [1]])
def test_vars_reject_containers(tmp_path: Path, value: object) -> None:
    data = current_document()
    data['agents']['a']['vars'] = {'bad': value}
    with pytest.raises(ValueError, match='vars'):
        load(tmp_path, data)


def test_variable_names_do_not_use_agent_merge_keywords(tmp_path: Path) -> None:
    data = current_document()
    data['presets'] = {'base': {'vars': {'extends': 'base', 'tools': 1}}}
    data['agents']['a'].update(extends='base', vars={'extends': 'own', 'assets': False})
    assert load(tmp_path, data).section(AGENTS).root['a'].vars == {
        'extends': 'own',
        'tools': 1,
        'assets': False,
    }


def test_unused_presets_also_require_scalar_vars(tmp_path: Path) -> None:
    data = current_document()
    data['presets'] = {'unused': {'vars': {'bad': {}}}}
    with pytest.raises(ConfigError, match=r'presets.unused.vars'):
        load(tmp_path, data)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
@pytest.mark.parametrize('place', ['vars', 'hook', 'asset', 'tool'])
def test_loader_rejects_nonfinite_numbers_in_every_json_value(
    tmp_path: Path,
    value: float,
    place: str,
) -> None:
    data = current_document()
    if place == 'vars':
        data['agents']['a']['vars'] = {'count': value}
        path = r'agents.a.vars.count'
    elif place == 'hook':
        data['hooks'] = {
            'context': {
                'kind': 'mcp',
                'server': 'notes',
                'tool': 'recall',
                'arguments': {'count': value},
            },
        }
        path = r'hooks.context.arguments.count'
    elif place == 'asset':
        data['assets'] = {
            'sources': {
                'default': {
                    'kind': 'mcp',
                    'server': 'notes',
                    'inject': {'count': value},
                },
            },
        }
        path = r'assets.sources.default.inject.count'
    else:
        data['agents']['a']['tools'] = [{'name': 'fetch', 'params': {'count': value}}]
        path = r'agents.a.tools\[0\].params.count'
    with pytest.raises(ConfigError, match=path + ': .*non-finite'):
        load(tmp_path, data)
