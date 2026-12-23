from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import click
import pytest
import yaml

from app.core.config.compression import compress_defaults
from app.core.config.exceptions import ConfigError
from app.core.config.upgrade import leaf_count
from app.core.config.upgrade import upgrade_config as _upgrade_config
from tests.unit.app.core.config.test_command import invoke_cli


def upgrade_config(
    document: dict[str, Any],
    *,
    rename_executors: bool = False,
    profiles: bool = True,
) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        _upgrade_config(document, rename_executors=rename_executors, profiles=profiles),
    )


def document() -> dict[str, Any]:
    return {
        'providers': {'p': {'adapter': 'openai', 'api_key': 'key', 'models': ['chat']}},
        'defaults': {'provider': 'p', 'model': 'chat'},
        'agents': {'a': {'description': 'Agent', 'instructions': 'Help'}},
    }


def test_models_at_every_removed_provider_location() -> None:
    data = document()
    data['agents']['a'].update(
        provider='p',
        model='chat',
        runtime={'kind': 'api', 'provider': 'p', 'model': 'chat'},
        subagents={'definitions': {'child': {'model': 'chat'}}},
    )
    data['channels'] = {
        'c': {
            'agents': ['a'],
            'router': {
                'provider': 'p',
                'model': 'chat',
                'allowed': ['a'],
                'shadow': {'provider': 'p', 'model': 'chat'},
            },
        },
    }
    result = upgrade_config(data)
    assert result['defaults']['model'] == 'p/chat'
    assert 'use' not in result['agents']['a']
    assert (
        result['agents']['a']['subagents']['definitions']['child']['model'] == 'p/chat'
    )
    assert result['channels']['c']['router'] == {
        'model': 'p/chat',
        'shadow': {'model': 'p/chat'},
    }
    assert data['defaults']['provider'] == 'p'


@pytest.mark.parametrize('owners', [[], ['p', 'q']])
def test_bare_models_require_one_owner(owners: list[str]) -> None:
    data = document()
    data['providers'] = {name: {'models': ['chat']} for name in owners}
    data['agents']['a']['model'] = 'chat'
    with pytest.raises(ConfigError, match=r'agents\.a\.model'):
        upgrade_config(data)


def test_model_names_containing_slashes_are_preserved() -> None:
    data = document()
    data['defaults']['model'] = 'openai/chat'
    assert upgrade_config(data)['defaults']['model'] == 'p/openai/chat'


def test_capability_lists_keep_only_catalog_differences() -> None:
    data = {
        'providers': {
            'p': {
                'models': ['claude-sonnet-5', 'custom'],
                'vision': ['claude-sonnet-5', 'custom'],
                'documents': [],
                'cache_control': ['claude-sonnet-5'],
            },
        },
    }
    assert upgrade_config(data)['providers']['p'] == {
        'models': {
            'claude-sonnet-5': {'documents': False},
            'custom': {'vision': True},
        },
    }


def test_value_references_preserve_files_and_literal_text() -> None:
    data = {
        'hooks': {
            'x': {
                'inject': {
                    'a': {'value_from': {'env': 'MISSING'}},
                    'b': {'value_from': {'file': '/not/read'}},
                    'c': '${UNCHANGED}',
                },
            },
        },
    }
    result = upgrade_config(data)
    assert result['hooks']['x']['inject'] == {
        'a': '${MISSING}',
        'b': {'value_from': {'file': '/not/read'}},
        'c': '${UNCHANGED}',
    }


def test_tools_and_media_preserve_customization_and_ambiguous_credentials() -> None:
    data = document()
    data['tools'] = {
        'fetch': {'kind': 'fetch'},
        'custom': {'kind': 'fetch'},
        'read_document': {'kind': 'read_document', 'description': 'custom'},
        'paint': {'kind': 'images', 'model': 'image', 'api_key': 'key'},
    }
    data['transcription'] = {'kind': 'openai', 'model': 'audio', 'api_key': 'key'}
    result = upgrade_config(data)
    assert result['tools'] == {
        'custom': {'kind': 'fetch'},
        'read_document': {'kind': 'read_document', 'description': 'custom'},
        'paint': {'kind': 'images', 'model': 'p/image'},
    }
    assert result['transcription'] == {'model': 'p/audio'}
    data['providers']['q'] = deepcopy(data['providers']['p'])
    assert upgrade_config(data)['tools']['paint'] == data['tools']['paint']
    data['tools']['paint']['base_url'] = 'https://different.test'
    assert upgrade_config(data)['tools']['paint'] == data['tools']['paint']


def test_mcp_hoists_shared_values_and_preserves_differing_asset_bindings() -> None:
    data = document()
    data['mcp_servers'] = {
        'memory': {'transport': 'http', 'url': 'https://memory.test'},
    }
    data['agents']['b'] = deepcopy(data['agents']['a'])
    for agent in data['agents'].values():
        agent['mcp'] = [
            {
                'server': 'memory',
                'allow': ['recall'],
                'inject': {'agent': 'default'},
                'bind': {'user': 'handle'},
            },
        ]
        agent['tools'] = [{'name': 'fetch'}, {'name': 'fetch', 'params': {'limit': 2}}]
    data['assets'] = {
        'sources': {
            'default': {
                'kind': 'mcp',
                'server': 'memory',
                'inject': {'agent': 'default'},
                'bind': {'user': 'memory_scope'},
            },
        },
    }
    result = upgrade_config(data)
    assert result['mcp_servers']['memory']['inject'] == {'agent': 'default'}
    assert 'bind' not in result['mcp_servers']['memory']
    assert result['mcp_servers']['memory']['allow'] == ['recall']
    assert result['agents']['a']['mcp'] == {
        'memory': {'bind': {'user': 'handle'}},
    }
    assert result['assets']['sources']['default']['bind'] == {'user': 'memory_scope'}
    assert result['agents']['a']['tools'] == [
        'fetch',
        {'name': 'fetch', 'params': {'limit': 2}},
    ]


def test_assets_drop_only_default_settings() -> None:
    data = document()
    data['agents']['a'].update(
        skills={'enabled': True, 'source': 'default', 'allow': []},
        commands={'enabled': False, 'source': 'custom'},
        subagents={'enabled': False, 'source': 'default', 'max_concurrency': 1},
        brief={'enabled': False, 'writable': False, 'source': 'default'},
    )
    agent = upgrade_config(data)['agents']['a']
    assert agent['assets'] == ['skills']
    assert agent['commands'] == {'source': 'custom'}
    assert not {'skills', 'subagents', 'brief'} & agent.keys()


def test_legacy_executors_require_explicit_renaming_everywhere() -> None:
    data = document()
    data['runners'] = {'box': {'token': 'r', 'executors': ['codex']}}
    data['agents']['a']['runtime'] = {
        'kind': 'runner',
        'executors': ['codex'],
        'claim_timeout': 12,
    }
    data['agents']['a']['fallback'] = {'kind': 'api', 'provider': 'p', 'model': 'chat'}
    data['tools'] = {'work': {'kind': 'runs', 'executors': ['codex']}}
    data['api_keys'] = {'key': {'runs': {'executors': ['codex']}}}
    with pytest.raises(ConfigError, match=r'executors.*codex'):
        upgrade_config(data)
    result = upgrade_config(data, rename_executors=True)
    assert result['runners'] == {'box': {'token': 'r'}}
    assert result['agents']['a']['use'] == ['box/codex/default', 'p/chat']
    assert result['agents']['a']['claim_timeout'] == 12
    assert result['tools']['work']['executors'] == ['box/codex/default']
    assert result['api_keys']['key']['runs']['executors'] == ['box/codex/default']


@pytest.mark.parametrize(
    'runners',
    [{}, {'x': {'executors': ['old']}, 'y': {'executors': ['old']}}],
)
def test_executor_rename_requires_one_owner(runners: dict[str, Any]) -> None:
    data = {
        'runners': runners,
        'agents': {'a': {'runtime': {'kind': 'runner', 'executors': ['old']}}},
    }
    with pytest.raises(ConfigError, match='old'):
        upgrade_config(data, rename_executors=True)


def test_profiles_are_deterministic_and_optional() -> None:
    data = document()
    data['agents'] = {name: {'model': 'pinned'} for name in ['a', 'b']}
    data['providers']['p']['models'].append('pinned')
    result = upgrade_config(data)
    assert result['profiles'] == {'p1': ['p/pinned']}
    assert [agent['use'] for agent in result['agents'].values()] == ['p1', 'p1']
    result = upgrade_config(data, profiles=False)
    assert 'profiles' not in result
    assert result['agents']['a']['use'] == ['p/pinned']


def test_router_subset_cannot_be_upgraded_silently() -> None:
    data = {'api_keys': {'k': {'agents': ['a', 'b'], 'router': {'allowed': ['a']}}}}
    with pytest.raises(ConfigError, match=r'api_keys\.k\.router\.allowed'):
        upgrade_config(data)


@pytest.mark.parametrize(
    ('data', 'path'),
    [
        ({'agents': []}, 'agents'),
        (
            {'agents': {'a': {'mcp': [{'server': 'x'}, {'server': 'x'}]}}},
            'agents.a.mcp',
        ),
        ({'agents': {'a': {'runtime': {'kind': 'unknown'}}}}, 'agents.a.runtime'),
        (
            {'providers': {'p': {'models': ['m'], 'vision': ['other']}}},
            'providers.p.vision',
        ),
        ({'providers': {'p': {'vision': 'bad'}}}, 'providers.p.vision'),
    ],
)
def test_unconvertible_shapes_name_the_path(data: dict[str, Any], path: str) -> None:
    with pytest.raises(ConfigError, match=path):
        upgrade_config(data)


def test_cli_preserves_environment_and_writes_counts(tmp_path: Path) -> None:
    src = tmp_path / 'old.yaml'
    src.write_text('hooks: {x: {inject: {key: {value_from: {env: UNSET}}}}}\n')
    result = invoke_cli(['config', 'upgrade', str(src)])
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.stdout)['hooks']['x']['inject']['key'] == '${UNSET}'
    assert 'setting values: 1 -> 1' in result.stderr


@pytest.mark.parametrize(
    'includes',
    [[], None, ['missing.yaml'], ['agents/../shared.yaml'], ['agents/*.yaml']],
)
def test_cli_refuses_includes_before_reading_or_writing(
    tmp_path: Path,
    includes: object,
) -> None:
    src = tmp_path / 'old.yaml'
    src.write_text(yaml.safe_dump({'includes': includes}))
    dest = tmp_path / 'new.yaml'
    dest.write_text('keep')
    result = invoke_cli(['config', 'upgrade', str(src), '-o', str(dest), '--check'])
    assert result.exit_code == 1
    assert 'includes: upgrade a single self-contained file' in result.stderr
    assert dest.read_text() == 'keep'
    assert not result.stdout


def test_cli_check_loads_with_process_environment_and_does_not_mix_yaml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / 'old.yaml'
    data = document()
    data['providers']['p']['api_key'] = {'value_from': {'env': 'UPGRADE_KEY'}}
    src.write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setenv('UPGRADE_KEY', 'test')
    dest = tmp_path / 'new.yaml'
    result = invoke_cli(['config', 'upgrade', str(src), '-o', str(dest), '--check'])
    assert result.exit_code == 0, result.output
    assert 'agents (1)' in result.stderr
    assert not result.stdout
    assert yaml.safe_load(dest.read_text())['defaults']['model'] == 'p/chat'
    monkeypatch.delenv('UPGRADE_KEY')
    result = invoke_cli(['config', 'upgrade', str(src), '--check'])
    assert result.exit_code == 1
    assert 'UPGRADE_KEY' in result.stderr


def test_leaf_count_counts_empty_containers() -> None:
    assert leaf_count({'empty': [], 'mapping': {}, 'nested': [False, None, 1]}) == 5


def test_original_v013_example_requires_a_compaction_decision() -> None:
    fixture = Path(__file__).with_name('fixtures') / 'huginn-v0.13.yaml'
    legacy = yaml.safe_load(fixture.read_text())
    with pytest.raises(ConfigError) as error:
        upgrade_config(legacy, rename_executors=True)
    assert 'agents.dev.compaction_model' in str(error.value)
    assert 'add an API entry to use or change defaults.model' in str(error.value)


def test_v013_example_with_explicit_compaction_choice_preserves_sections(
    tmp_path: Path,
) -> None:
    from app.core.application import App
    from app.core.config.loader import load_config
    from app.core.config.registry import SectionRegistry
    from app.core.providers.bootstrap import BootstrapProvider
    from app.features.mcp.config import MCP_SERVERS
    from app.providers import HuginnProvider
    from tests.unit.app.core.config.test_command import _AnyEnvironment

    fixture = Path(__file__).with_name('fixtures') / 'huginn-v0.13.yaml'
    legacy = yaml.safe_load(fixture.read_text())
    legacy['agents']['dev'].update(provider='bifrost', model='claude-sonnet-5')
    upgraded = upgrade_config(legacy, rename_executors=True)
    path = tmp_path / 'upgraded.yaml'
    path.write_text(yaml.safe_dump(upgraded, sort_keys=False))
    registry = (
        App().build(BootstrapProvider(), HuginnProvider()).resolve(SectionRegistry)
    )
    actual = load_config(path, registry, _AnyEnvironment())
    current = yaml.safe_load(
        (Path(__file__).resolve().parents[5] / 'huginn.example.yaml').read_text(),
    )
    # An upgrade never widens the path guard by itself.
    current['assets']['sources']['default'].pop('read_only_tools')
    current['providers']['openai']['models'] = {
        'gpt-5-mini': {'vision': False, 'documents': False},
    }
    current['providers']['anthropic']['models'] = {'claude-sonnet-5': {'cache': False}}
    current['providers']['bifrost']['models'] = {
        'claude-sonnet-5': {'vision': False, 'documents': False},
        'openai/gpt-5.6-sol': {'vision': False, 'documents': False},
    }
    current['profiles'] = {}
    current.pop('presets')
    # A v0.13 file has no tasks.
    current.pop('tasks')
    current['tools'].pop('tasks')
    current['agents']['scout']['tools'].remove('tasks')
    current['agents']['scout'].pop('extends')
    for agent in current['agents'].values():
        agent.pop('vars', None)
    current['mcp_servers']['memory']['inject'] = {'agent': 'default'}
    current['mcp_servers']['memory']['bind'].pop('agent')
    current['agents']['scout']['use'] = ['bifrost/claude-sonnet-5']
    current['agents']['dev']['use'] = [
        'workstation/dev-codex/default',
        'bifrost/claude-sonnet-5',
    ]
    for kind in ('subagents', 'brief'):
        current['agents']['scout'].pop(kind)
    # The upgrade keeps the globs the v0.13 file spelled out, so they still win.
    current['assets']['sources']['default']['globs'] = legacy['assets']['sources'][
        'default'
    ]['globs']
    for name in ('read_document', 'write_document', 'fetch'):
        current['tools'][name] = legacy['tools'][name]
    for tool in ('runs', 'schedules'):
        current['tools'][tool]['executors'] = ['workstation/dev-codex/default']
    current['api_keys']['web-frontend']['runs']['executors'] = [
        'workstation/dev-codex/default',
    ]
    path.write_text(yaml.safe_dump(current, sort_keys=False))
    expected = load_config(path, registry, _AnyEnvironment())
    servers = expected.section(MCP_SERVERS).root
    servers['memory'] = servers['memory'].model_copy(update={'bind': {}})
    assert actual.sections == expected.sections
    compressed = compress_defaults(upgraded, registry)
    path.write_text(yaml.safe_dump(compressed, sort_keys=False))
    assert load_config(path, registry, _AnyEnvironment()).sections == actual.sections
    counts = {section: leaf_count(value) for section, value in compressed.items()}
    from app.core.config.upgrade import verify_equivalence
    from app.core.config.upgrade_oracle import compress_runtime_defaults

    compressed = compress_runtime_defaults(compressed, registry)
    verify_equivalence(legacy, compressed, rename_executors=True, registry=registry)
    counts = {section: leaf_count(value) for section, value in compressed.items()}
    # 97 counts the fixture's old globs and the spelled-out MCP tools and brief path.
    assert leaf_count(compressed) <= 97, counts


@pytest.mark.parametrize(
    ('data', 'path'),
    [
        ({'x': {'value_from': {'env': 'bad name'}}}, 'value_from.env'),
        ({'x': {'value_from': {'env': 'X', 'file': 'x'}}}, 'value_from'),
        ({'defaults': {'provider': ''}}, 'defaults.model'),
        ({'defaults': {'provider': [], 'model': 'x'}}, 'defaults.provider'),
        (
            {'defaults': {'model': 'm'}, 'providers': {'p': {'models': 'bad'}}},
            'providers.p.models',
        ),
        ({'agents': {'a': {'tools': {}}}}, 'agents.a.tools'),
        ({'agents': {'a': {'assets': 'skills'}}}, 'agents.a.assets'),
        ({'agents': {'a': {'skills': {'enabled': 'yes'}}}}, 'agents.a.skills.enabled'),
        (
            {'agents': {'a': {'assets': ['skills'], 'skills': {'enabled': False}}}},
            'agents.a.skills.enabled',
        ),
        (
            {'agents': {'a': {'runtime': {'kind': 'runner', 'executors': []}}}},
            'agents.a.runtime.executors',
        ),
        (
            {'agents': {'a': {'runtime': {'kind': 'api', 'unexpected': True}}}},
            'agents.a.runtime.unexpected',
        ),
        ({'agents': {'a': {'fallback': {'kind': 'api'}}}}, 'agents.a.fallback'),
        (
            {'agents': {'a': {'use': ['p/m'], 'model': 'x', 'provider': 'p'}}},
            'agents.a.use',
        ),
        ({'runners': {'r': {'executors': 'x'}}}, 'runners.r.executors'),
        (
            {'runners': {'r': {}}, 'tools': {'t': {'kind': 'runs', 'executors': 'x'}}},
            'tools.t.executors',
        ),
        ({'tools': {'t': {'kind': 'runs', 'executors': [2]}}}, 'tools.t.executors'),
    ],
)
def test_more_conversion_errors_have_paths(data: dict[str, Any], path: str) -> None:
    with pytest.raises(ConfigError, match=path):
        upgrade_config(data)


@pytest.mark.parametrize(
    'text',
    ['[]', 'agents: [', 'agents: {a: {instructions: 2026-01-01}}', 'x: &x [*x]'],
)
def test_cli_bad_input_exits_one_without_creating_output(
    tmp_path: Path,
    text: str,
) -> None:
    src = tmp_path / 'old.yaml'
    src.write_text(text)
    dest = tmp_path / 'new.yaml'
    result = invoke_cli(['config', 'upgrade', str(src), '-o', str(dest)])
    assert result.exit_code == 1, result.exception
    assert result.stderr
    assert not dest.exists()


def test_cli_missing_files_and_invalid_destination(tmp_path: Path) -> None:
    assert invoke_cli(['config', 'upgrade', str(tmp_path / 'missing')]).exit_code == 1
    src = tmp_path / 'old.yaml'
    src.write_text('{}')
    assert (
        invoke_cli(
            [
                'config',
                'upgrade',
                str(src),
                '-o',
                str(tmp_path / 'missing' / 'new.yaml'),
            ],
        ).exit_code
        == 1
    )


def test_agent_provider_applies_to_runtime_and_fallback_models() -> None:
    data = document()
    data['providers']['q'] = deepcopy(data['providers']['p'])
    data['agents']['a'].update(
        provider='p',
        model='chat',
        runtime={'kind': 'api', 'model': 'chat'},
    )
    assert 'use' not in upgrade_config(data)['agents']['a']


def test_executor_models_and_chain_budgets_are_preserved() -> None:
    data = document()
    data['runners'] = {'r': {'executors': ['r/codex/main']}}
    data['agents']['a'].update(
        turn_timeout=600,
        runtime={
            'kind': 'runner',
            'executors': [{'r/codex/main': 'fast'}, {'r/codex/main': 'slow'}],
            'turn_timeout': 600,
        },
        fallback={'kind': 'api', 'model': 'chat', 'turn_timeout': 600},
    )
    agent = upgrade_config(data)['agents']['a']
    assert agent['use'] == [
        {'r/codex/main': 'fast'},
        {'r/codex/main': 'slow'},
        'p/chat',
    ]
    assert agent['turn_timeout'] == 600
    data['agents']['a']['fallback']['turn_timeout'] = 300
    with pytest.raises(ConfigError, match=r'agents.a.fallback.turn_timeout'):
        upgrade_config(data)


def test_pure_upgrade_preserves_input_and_existing_key_order() -> None:
    data = document()
    before = deepcopy(data)
    result = upgrade_config(data)
    assert data == before
    assert list(result) == list(data)
    assert list(result['defaults']) == ['model']


def test_cli_flags_and_help(tmp_path: Path) -> None:
    data = document()
    data['runners'] = {'r': {'executors': ['old']}}
    for agent in ['a', 'b']:
        data['agents'][agent] = {
            'description': agent,
            'instructions': 'help',
            'runtime': {'kind': 'runner', 'executor': 'old'},
        }
    src = tmp_path / 'old.yaml'
    src.write_text(yaml.safe_dump(data))
    result = invoke_cli(['config', 'upgrade', str(src)])
    assert result.exit_code == 1
    assert '--rename-executors' in result.stderr
    result = invoke_cli(
        ['config', 'upgrade', str(src), '--rename-executors', '--no-profiles'],
    )
    assert result.exit_code == 0, result.output
    upgraded = yaml.safe_load(result.stdout)
    assert 'profiles' not in upgraded
    assert upgraded['agents']['b']['use'] == ['r/old/default']
    result = invoke_cli(['config', 'upgrade', '--help'])
    assert result.exit_code == 0
    # NOTE: Rich colors help on CI, and escape codes split the words being matched
    text = ' '.join(click.unstyle(result.stdout).replace('│', '').split())
    assert 'includes are refused' in text
    assert 'Comments are lost' in text


@pytest.mark.parametrize(
    ('fallback', 'path'),
    [
        ({'kind': 'runner'}, 'fallback.kind'),
        ({'kind': 'api', 'extra': True}, 'fallback.extra'),
        ({'kind': 'api'}, 'fallback.model'),
    ],
)
def test_unconvertible_fallbacks_name_the_path(
    fallback: dict[str, Any],
    path: str,
) -> None:
    data = {
        'runners': {'r': {}},
        'agents': {
            'a': {
                'runtime': {'kind': 'runner', 'executors': ['r/codex/main']},
                'fallback': fallback,
            },
        },
    }
    with pytest.raises(ConfigError, match=path):
        upgrade_config(data)


def test_mcp_different_or_missing_injections_stay_local() -> None:
    data = {
        'agents': {
            'a': {'mcp': [{'server': 's', 'inject': {'role': 'a'}}]},
            'b': {'mcp': [{'server': 's'}]},
        },
        'mcp_servers': {'s': {'url': 'https://test'}},
    }
    result = upgrade_config(data)
    assert result['mcp_servers']['s'] == data['mcp_servers']['s']
    assert result['agents']['a']['mcp']['s'] == {'inject': {'role': 'a'}}
    assert result['agents']['b']['mcp']['s'] == {}


def test_media_gemini_and_provider_base_url_match_exactly() -> None:
    data = {
        'providers': {
            'google': {
                'adapter': 'gemini',
                'api_key': 'token',
                'base_url': 'https://gateway.test/v1beta',
            },
        },
        'tools': {
            'draw': {
                'kind': 'images',
                'vendor': 'gemini',
                'api_key': 'token',
                'model': 'image',
                'base_url': 'https://gateway.test',
            },
        },
    }
    result = upgrade_config(data)
    assert result['tools']['draw'] == {'kind': 'images', 'model': 'google/image'}
    data['tools']['draw']['vendor'] = 'openai'
    assert upgrade_config(data)['tools']['draw'] == data['tools']['draw']


def test_unservable_runtime_only_model_errors_at_its_path() -> None:
    data = document()
    data.pop('defaults')
    data['agents']['a'].update(provider='p', runtime={'kind': 'api', 'model': 'chat'})
    with pytest.raises(ConfigError, match=r'^agents\.a\.runtime\.model:'):
        upgrade_config(data)


def test_router_provider_without_model_inherits_default_model() -> None:
    data = document()
    data['api_keys'] = {
        'key': {
            'agents': ['a'],
            'router': {'provider': 'p', 'fallback': 'a', 'allowed': ['a']},
        },
    }
    assert upgrade_config(data)['api_keys']['key']['router'] == {
        'model': 'p/chat',
        'fallback': 'a',
    }


def test_upgrade_keeps_locale_and_time_zone_defaults() -> None:
    data = document()
    data['defaults'].update({'locale': 'zh-TW', 'time_zone': 'Asia/Taipei'})
    result = upgrade_config(data)
    assert result['defaults']['locale'] == 'zh-TW'
    assert result['defaults']['time_zone'] == 'Asia/Taipei'
