from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig
from app.core.config.upgrade import verify_equivalence
from app.features.agents.config import AGENTS
from app.features.agents.entities import TurnScope, resolve_bindings
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_mcp_defaults import current_document
from tests.unit.app.core.config.test_upgrade import upgrade_config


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


def legacy_roles() -> dict[str, Any]:
    data = current_document()
    data['defaults'] = {'provider': 'p', 'model': 'chat'}
    data['mcp_servers']['notes'] = {'transport': 'http', 'url': 'https://notes.test'}
    data['hooks'] = {}
    data['assets'] = {'sources': {}}
    data['presets'] = {}
    for name in ('a', 'b'):
        data['presets'][name] = {
            'hooks': [name],
            'skills': {'enabled': True, 'source': name},
            'mcp': [
                {'server': 'notes', 'inject': {'agent': name}, 'allow': ['recall']},
            ],
        }
        data['agents'][name] = {
            'extends': name,
            'description': name,
            'instructions': 'Help',
        }
        data['hooks'][name] = {
            'kind': 'mcp',
            'server': 'notes',
            'tool': 'recall',
            'arguments': {'agent': name, 'user': 'shared'},
        }
        data['assets']['sources'][name] = {
            'kind': 'mcp',
            'server': 'notes',
            'inject': {'agent': name},
        }
    return data


def test_upgrade_consolidates_roles_and_oracle_checks_vars(tmp_path: Path) -> None:
    old = legacy_roles()
    new = upgrade_config(old)
    assert len(new['hooks']) == 1
    assert len(new['assets']['sources']) == 1
    assert new['presets']['a']['vars'] == {'agent': 'a'}
    assert new['presets']['b']['vars'] == {'agent': 'b'}
    assert new['mcp_servers']['notes']['bind'] == {'agent': 'vars.agent'}
    verify_equivalence(old, new, registry=registry())
    load(tmp_path, new)
    bad = deepcopy(new)
    bad['presets']['a']['vars']['agent'] = 'wrong'
    with pytest.raises(ConfigError):
        verify_equivalence(old, bad, registry=registry())


def test_variable_names_do_not_use_agent_merge_keywords(tmp_path: Path) -> None:
    data = current_document()
    data['presets'] = {'base': {'vars': {'extends': 'base', 'tools': 1}}}
    data['agents']['a'].update(extends='base', vars={'extends': 'own', 'assets': False})
    assert load(tmp_path, data).section(AGENTS).root['a'].vars == {
        'extends': 'own',
        'tools': 1,
        'assets': False,
    }


@pytest.mark.parametrize(
    'value',
    [0, False, None, '', 'with spaces / and punctuation!'],
)
def test_upgrade_consolidates_multiple_scalar_values(
    tmp_path: Path,
    value: object,
) -> None:
    old = legacy_roles()
    old['hooks']['a']['arguments']['limit'] = value
    old['hooks']['b']['arguments']['limit'] = 3
    new = upgrade_config(old)
    assert len(new['hooks']) == 1
    assert new['presets']['a']['vars']['limit'] == value
    verify_equivalence(old, new, registry=registry())
    load(tmp_path, new)


def test_consolidation_retains_definitions_with_no_consuming_agent() -> None:
    old = legacy_roles()
    old['hooks']['orphan'] = deepcopy(old['hooks']['a'])
    old['hooks']['orphan']['arguments']['agent'] = 'orphan'
    new = upgrade_config(old)
    assert 'orphan' in new['hooks']
    assert len(new['hooks']) == 2
    verify_equivalence(old, new, registry=registry())


def test_existing_var_with_another_value_gets_a_unique_name() -> None:
    old = legacy_roles()
    old['presets']['a']['vars'] = {'agent': 'other-use'}
    new = upgrade_config(old)
    assert new['presets']['a']['vars']['agent'] == 'other-use'
    assert new['presets']['a']['vars']['agent_2'] == 'a'
    assert new['mcp_servers']['notes']['bind'] == {'agent': 'vars.agent_2'}
    verify_equivalence(old, new, registry=registry())


def test_converter_keeps_telegram_webhook_urls_on_channels() -> None:
    old = legacy_roles()
    old['channels'] = {
        name: {
            'kind': 'telegram',
            'token': name,
            'secret_token': name,
            'agent': 'a',
            'webhook_base_url': 'https://hooks.test',
        }
        for name in ('one', 'two')
    }
    new = upgrade_config(old)
    assert 'webhook_base_url' not in new.get('defaults', {})
    assert all(
        channel['webhook_base_url'] == 'https://hooks.test'
        for channel in new['channels'].values()
    )
    verify_equivalence(old, new, registry=registry())


def test_unused_presets_also_require_scalar_vars(tmp_path: Path) -> None:
    data = current_document()
    data['presets'] = {'unused': {'vars': {'bad': {}}}}
    with pytest.raises(ConfigError, match=r'presets.unused.vars'):
        load(tmp_path, data)


def test_oracle_distinguishes_boolean_vars_from_zero() -> None:
    old = legacy_roles()
    old['hooks']['a']['arguments']['flag'] = False
    old['hooks']['b']['arguments']['flag'] = True
    new = upgrade_config(old)
    new['presets']['a']['vars']['flag'] = 0
    with pytest.raises(ConfigError, match='runtime behavior'):
        verify_equivalence(old, new, registry=registry())


def test_upgrade_hoists_shared_role_fields_into_the_parent(tmp_path: Path) -> None:
    old = legacy_roles()
    old['presets']['base'] = {'tools': []}
    for name in ('a', 'b'):
        old['presets'][name]['extends'] = 'base'
        old['presets'][name]['commands'] = {'enabled': True, 'source': name}
        old['presets'][name]['subagents'] = {'enabled': True, 'source': name}
    new = upgrade_config(old)
    base = new['presets']['base']
    assert base['hooks']
    assert set(base['assets']) == {'skills', 'commands', 'subagents'}
    for kind in ('skills', 'commands', 'subagents'):
        assert base[kind]['source'] == 'shared'
    assert set(new['assets']['sources']) == {'shared'}
    for name in ('a', 'b'):
        for key in ('hooks', 'assets', 'skills', 'commands', 'subagents', 'mcp'):
            assert key not in new['presets'][name]
        assert new['presets'][name]['vars'] == {'agent': name}
    verify_equivalence(old, new, registry=registry())
    load(tmp_path, new)


def test_parent_hoisting_respects_missing_values_and_parent_conflicts() -> None:
    from app.core.config.variables import hoist_presets

    data = current_document()
    data['presets'] = {'base': {'max_iterations': 7}}
    data['agents']['a'].update(extends='base', max_iterations=9, hooks=[])
    data['agents']['b'].update(extends='base', max_iterations=9)
    new = cast(dict[str, Any], hoist_presets(data))
    assert new['presets']['base']['max_iterations'] == 7
    assert 'hooks' not in new['presets']['base']
    assert new['agents']['a']['max_iterations'] == 9
    assert new['agents']['b']['max_iterations'] == 9


def test_parent_hoisting_checks_multiple_inheritance_and_other_consumers() -> None:
    from app.core.config.variables import hoist_presets

    data = current_document()
    data['presets'] = {
        'base': {},
        'other': {'max_iterations': 4},
        'role': {'extends': 'base', 'max_iterations': 9, 'tool_timeout': 10},
    }
    data['agents']['a'].update(
        extends=['base', 'other'],
        max_iterations=9,
        tool_timeout=10,
    )
    data['agents']['b'].update(extends='role')
    new = cast(dict[str, Any], hoist_presets(data))
    assert new['presets']['base'] == {'tool_timeout': 10}
    assert new['agents']['a']['max_iterations'] == 9


def test_upgrade_reaches_a_fixpoint_after_preset_and_server_hoisting() -> None:
    from app.core.config.variables import consolidate_variables

    old = legacy_roles()
    old['presets']['base'] = {}
    for name in ('a', 'b'):
        old['presets'][name]['extends'] = 'base'
    new = upgrade_config(old)
    assert new['presets']['base']['mcp'] == {'notes': {}}
    assert new['mcp_servers']['notes']['bind'] == {'agent': 'vars.agent'}
    assert consolidate_variables(new) == new
    verify_equivalence(old, new, registry=registry())


def majority_document() -> dict[str, Any]:
    data = current_document()
    data['presets'] = {'base': {}}
    data['agents'] = cast(
        dict[str, Any],
        {
            name: {'extends': 'base', 'description': name, 'instructions': 'Help'}
            for name in ('a', 'b', 'c', 'different', 'empty')
        },
    )
    for name in ('a', 'b', 'c'):
        data['agents'][name]['tools'] = ['read_document', 'fetch', 'write_document']
    data['agents']['different']['tools'] = ['fetch']
    return data


def test_majority_hoisting_adds_empty_override_and_reduces_leaves(
    tmp_path: Path,
) -> None:
    from app.core.config.upgrade import leaf_count
    from app.core.config.upgrade_oracle import compare_projections, project_current
    from app.core.config.variables import consolidate_variables

    data = majority_document()
    new = cast(dict[str, Any], consolidate_variables(data))
    assert new['presets']['base']['tools']
    assert new['agents']['empty']['tools'] == []
    assert new['agents']['different']['tools'] == [{'name': 'fetch'}]
    for name in ('a', 'b', 'c'):
        assert 'tools' not in new['agents'][name]
    assert leaf_count(new) < leaf_count(data)
    compare_projections(project_current(data), project_current(new))
    load(tmp_path, new)


def test_majority_hoisting_preserves_a_missing_mcp_mapping(tmp_path: Path) -> None:
    from app.core.config.variables import consolidate_variables

    data = majority_document()
    for agent in data['agents'].values():
        agent.pop('tools', None)
    for name in ('a', 'b', 'c', 'different'):
        data['agents'][name]['mcp'] = {'notes': {'allow': ['recall', 'search']}}
    new = cast(dict[str, Any], consolidate_variables(data))
    assert new['presets']['base']['mcp'] == {'notes': {'allow': ['recall', 'search']}}
    assert new['agents']['empty']['mcp'] == {}
    load(tmp_path, new)


def test_majority_hoisting_skips_candidates_without_a_leaf_saving() -> None:
    from app.core.config.variables import consolidate_variables

    data = majority_document()
    for agent in data['agents'].values():
        agent.pop('tools', None)
    for name in ('a', 'b', 'c'):
        data['agents'][name]['max_iterations'] = 7
    data['agents']['different']['max_iterations'] = 9
    del data['agents']['c']
    del data['agents']['different']
    data['presets']['base']['max_completion_tokens'] = 100
    new = cast(dict[str, Any], consolidate_variables(data))
    assert 'max_iterations' not in new['presets']['base']


def test_majority_hoisting_rejects_an_empty_hook_override_that_cannot_clear_hooks() -> (
    None
):
    from app.core.config.variables import consolidate_variables

    data = majority_document()
    data['hooks'] = {'notice': {'kind': 'shell', 'command': ['true']}}
    for name in ('a', 'b', 'c', 'different'):
        data['agents'][name]['hooks'] = ['notice']
    new = cast(dict[str, Any], consolidate_variables(data))
    assert 'hooks' not in new['presets']['base']
    assert 'hooks' not in new['agents']['empty']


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
