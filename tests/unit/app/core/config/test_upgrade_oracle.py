import json
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from app.core.config import commands
from app.core.config import upgrade as converter
from app.core.config.exceptions import ConfigError
from app.core.config.loader import _expand_presets, _merge_agent_dict, load_config
from app.core.config.upgrade import (
    _v013_expand_presets,
    migration_notes,
    verify_equivalence,
)
from tests.unit.app.core.config.test_command import invoke_cli
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_upgrade import document, upgrade_config


def rich_document() -> dict[str, Any]:
    data = document()
    data['providers']['p']['models'].extend(['child', 'image'])
    data['runners'] = {
        'box': {'token': '${RUNNER_KEY}', 'executors': ['box/codex/main']},
    }
    data['tools'] = {
        'work': {'kind': 'runs', 'executors': ['box/codex/main']},
        'image': {
            'kind': 'images',
            'vendor': 'gemini',
            'model': 'image',
            'api_key': '${IMAGE_KEY}',
        },
    }
    data['mcp_servers'] = {
        'memory': {
            'transport': 'http',
            'url': 'https://memory.test',
            'inject': {'tenant': '${TENANT}'},
        },
    }
    data['assets'] = {
        'sources': {
            'default': {'kind': 'filesystem', 'root': '.'},
            'custom': {'kind': 'filesystem', 'root': 'custom'},
        },
    }
    data['agents']['a'].update(
        runtime={
            'kind': 'runner',
            'executors': [{'box/codex/main': 'fast'}],
            'claim_timeout': 12,
        },
        fallback={'kind': 'api'},
        tools=[
            {
                'name': 'work',
                'params': {'executor': 'box/codex/main'},
                'inject': {'cwd': '/repo'},
                'bind': {'chat': 'conversation.chat_id'},
            },
        ],
        mcp=[
            {
                'server': 'memory',
                'allow': ['recall'],
                'delegate': ['recall'],
                'inject': {'user': 'alice'},
                'bind': {'chat': 'conversation.chat_id'},
            },
        ],
        skills={'enabled': True, 'source': 'custom', 'allow': ['foo']},
        subagents={
            'enabled': True,
            'definitions': {
                'child': {
                    'description': 'Child',
                    'instructions': 'Help',
                    'model': 'child',
                },
            },
        },
        brief={'enabled': True, 'writable': False, 'writers': ['alice']},
    )
    data['channels'] = {
        'c': {
            'agents': ['a'],
            'router': {
                'allowed': ['a'],
                'fallback': 'a',
                'model': 'chat',
                'history_turns': 3,
            },
        },
    }
    data['api_keys'] = {
        'key': {
            'token': '${API_KEY}',
            'agents': ['a'],
            'runs': {'executors': ['box/codex/main']},
        },
    }
    return data


@pytest.mark.parametrize(
    ('path', 'value', 'difference'),
    [
        (('agents', 'a', 'mcp', 'memory', 'allow'), [], 'agents.a.mcp.memory.allow'),
        (
            ('agents', 'a', 'mcp', 'memory', 'delegate'),
            [],
            'agents.a.mcp.memory.delegate',
        ),
        (
            ('mcp_servers', 'memory', 'inject', 'user'),
            'bob',
            'agents.a.mcp.memory.inject.user',
        ),
        (
            ('mcp_servers', 'memory', 'bind', 'chat'),
            'other',
            'agents.a.mcp.memory.bind.chat',
        ),
        (
            ('agents', 'a', 'subagents', 'max_concurrency'),
            5,
            'agents.a.assets.subagents.max_concurrency',
        ),
        (('assets', 'max_entries'), 99, 'agents.a.assets.skills.max_entries'),
        (
            ('providers', 'p', 'models', 'chat', 'documents'),
            True,
            'capabilities.p/chat.documents',
        ),
        (
            ('providers', 'p', 'models', 'chat', 'cache'),
            True,
            'capabilities.p/chat.cache',
        ),
        (
            ('agents', 'a', 'use', 0),
            {'box/codex/main': 'slow'},
            'agents.a.chain[0].model',
        ),
        (('agents', 'a', 'use', 1), 'p/child', 'agents.a.chain[1].api'),
        (('agents', 'a', 'claim_timeout'), 90, 'agents.a.chain[0].claim_timeout'),
        (('agents', 'a', 'turn_timeout'), 900, 'agents.a.budget.turn_timeout'),
        (('agents', 'a', 'max_iterations'), 19, 'agents.a.budget.max_iterations'),
        (('agents', 'a', 'tool_timeout'), 120, 'agents.a.budget.tool_timeout'),
        (
            ('agents', 'a', 'max_completion_tokens'),
            4096,
            'agents.a.budget.max_completion_tokens',
        ),
        (('agents', 'a', 'tools', 0, 'name'), 'other', 'agents.a.tools[0].name'),
        (('tools', 'work', 'kind'), 'schedules', 'agents.a.tools[0].kind'),
        (
            ('agents', 'a', 'tools', 0, 'params', 'executor'),
            'box/codex/other',
            'agents.a.tools[0].params.executor',
        ),
        (
            ('agents', 'a', 'tools', 0, 'inject', 'cwd'),
            '/other',
            'agents.a.tools[0].inject.cwd',
        ),
        (
            ('agents', 'a', 'tools', 0, 'bind', 'chat'),
            'other',
            'agents.a.tools[0].bind.chat',
        ),
        (('agents', 'a', 'mcp'), {}, 'agents.a.mcp.memory'),
        (('agents', 'a', 'assets'), [], 'agents.a.assets.skills'),
        (
            ('agents', 'a', 'skills', 'source'),
            'default',
            'agents.a.assets.skills.source',
        ),
        (('agents', 'a', 'skills', 'allow'), [], 'agents.a.assets.skills.allow'),
        (
            ('assets', 'sources', 'custom', 'root'),
            'other',
            'agents.a.assets.skills.source_config.root',
        ),
        (('agents', 'a', 'brief', 'writable'), True, 'agents.a.assets.brief.writable'),
        (('agents', 'a', 'brief', 'writers'), [], 'agents.a.assets.brief.writers'),
        (
            ('agents', 'a', 'subagents', 'definitions', 'child', 'model'),
            'p/chat',
            'agents.a.assets.definitions.child.model',
        ),
        (
            ('providers', 'p', 'models', 'chat', 'vision'),
            True,
            'capabilities.p/chat.vision',
        ),
        (('channels', 'c', 'agents'), [], 'routers.channels.c.candidates'),
        (
            ('channels', 'c', 'router', 'fallback'),
            'other',
            'routers.channels.c.fallback',
        ),
        (
            ('channels', 'c', 'router', 'history_turns'),
            9,
            'routers.channels.c.history_turns',
        ),
        (
            ('channels', 'c', 'router', 'min_confidence'),
            0.5,
            'routers.channels.c.min_confidence',
        ),
        (('tools', 'work', 'executors'), [], 'permissions.tools.work'),
        (('api_keys', 'key', 'runs', 'executors'), [], 'permissions.api_keys.key'),
        (('runners', 'box', 'token'), '${OTHER}', 'runners.box.token'),
        (('tools', 'image', 'api_key'), '${OTHER}', 'media.tools.image.api_key'),
        (('tools', 'image', 'model'), 'other', 'media.tools.image.model'),
        (('tools', 'image', 'vendor'), 'openai', 'media.tools.image.vendor'),
        (
            ('tools', 'image', 'base_url'),
            'https://other.test',
            'media.tools.image.base_url',
        ),
    ],
)
def test_oracle_catches_runtime_projection_changes(
    path: tuple[str | int, ...],
    value: object,
    difference: str,
) -> None:
    old = rich_document()
    new = upgrade_config(old)
    parent = cast(Any, new)
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(ConfigError) as error:
        verify_equivalence(old, new)
    assert difference in str(error.value)
    assert 'old=' in str(error.value)
    assert 'new=' in str(error.value)


def test_every_upgrade_checks_the_converter_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = converter.upgrade_chains

    def broken(
        data: converter.Document,
        *,
        profiles: bool = True,
    ) -> converter.Document:
        result = original(data, profiles=profiles)
        cast(dict[str, Any], result)['agents']['a']['tool_timeout'] = 999
        return result

    monkeypatch.setattr(converter, 'upgrade_chains', broken)
    with pytest.raises(
        ConfigError,
        match=r'agents.a.budget.tool_timeout: old=60.*new=999',
    ):
        upgrade_config(document())


def test_cli_checks_compression_even_without_check_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / 'old.yaml'
    source.write_text(yaml.safe_dump(document()))
    dest = tmp_path / 'new.yaml'
    dest.write_text('keep')
    original = commands.compress_defaults

    def broken(
        data: converter.Document,
        sections: commands.SectionRegistry,
    ) -> converter.Document:
        result = original(data, sections)
        cast(dict[str, Any], result)['agents']['a']['tool_timeout'] = 999
        return result

    monkeypatch.setattr(commands, 'compress_defaults', broken)
    result = invoke_cli(['config', 'upgrade', str(source), '-o', str(dest)])
    assert result.exit_code == 1
    assert 'agents.a.budget.tool_timeout' in result.stderr
    assert 'old=' in result.stderr
    assert 'new=' in result.stderr
    assert dest.read_text() == 'keep'
    assert not result.stdout


@pytest.mark.parametrize('key', ['mcp', 'use', 'tools', 'assets'])
def test_current_merge_replaces_collection_fields_wholesale(key: str) -> None:
    assert _merge_agent_dict({key: {'private': {'secret': True}}}, {key: {}}) == {
        key: {},
    }
    assert _merge_agent_dict({key: ['private']}, {key: []}) == {key: []}


@pytest.mark.parametrize('override', [{}, {'public': ['search']}])
def test_current_loader_removes_preset_mcp_with_an_explicit_override(
    tmp_path: Path,
    override: dict[str, Any],
) -> None:
    data = dict[str, Any](version=2, **document())
    data['defaults'] = {'model': 'p/chat'}
    data['mcp_servers'] = {
        name: {'transport': 'http', 'url': f'https://{name}.test'}
        for name in ('private', 'public')
    }
    data['presets'] = {'base': {'mcp': {'private': ['secret']}}}
    data['agents']['a'].update(extends='base', mcp=override)
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data))
    config = load_config(path, registry())
    agent = config.sections['agents'].model_dump(mode='json')['a']
    assert set(agent['mcp']) == set(override)


@pytest.mark.parametrize('kind', ['skills', 'commands', 'subagents', 'brief'])
def test_disabled_preset_asset_keeps_its_effective_switch(kind: str) -> None:
    data = document()
    data['presets'] = {'base': {kind: {'enabled': True}}}
    data['agents']['a'].update(extends='base', **{kind: {'enabled': False}})
    result = upgrade_config(data)
    assert cast(dict[str, Any], _expand_presets(result))['agents']['a']['assets'] == []


@pytest.mark.parametrize('kind', ['skills', 'commands', 'subagents'])
def test_explicit_default_asset_source_and_allow_override_the_preset(
    tmp_path: Path,
    kind: str,
) -> None:
    data = document()
    data['assets'] = {
        'sources': {
            name: {'kind': 'filesystem', 'root': str(tmp_path / name)}
            for name in ('default', 'custom')
        },
    }
    data['presets'] = {
        'base': {kind: {'enabled': True, 'source': 'custom', 'allow': ['foo']}},
    }
    data['agents']['a'].update(
        extends='base',
        **{kind: {'source': 'default', 'allow': []}},
    )
    before = cast(dict[str, Any], _v013_expand_presets(deepcopy(data)))
    result = upgrade_config(data)
    after = cast(dict[str, Any], _expand_presets(deepcopy(result)))
    assert after['agents']['a'][kind] == {
        key: value
        for key, value in before['agents']['a'][kind].items()
        if key != 'enabled'
    }
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(result))
    agent = (
        load_config(path, registry()).sections['agents'].model_dump(mode='json')['a']
    )
    assert agent[kind]['source'] == 'default'
    assert agent[kind]['allow'] == []


def test_oracle_preserves_environment_reference_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = rich_document()
    monkeypatch.setenv('TENANT', 'must-not-appear')
    new = upgrade_config(old)
    verify_equivalence(old, new)
    new['mcp_servers']['memory']['inject']['tenant'] = 'must-not-appear'
    with pytest.raises(ConfigError, match=r'old=\x27\$\{TENANT\}\x27'):
        verify_equivalence(old, new)


@pytest.mark.parametrize('empty', [False, True])
def test_legacy_collection_merges_survive_the_new_replacement_semantics(
    empty: bool,
) -> None:
    old = document()
    old['mcp_servers'] = {
        name: {'transport': 'http', 'url': f'https://{name}.test'}
        for name in ('private', 'public')
    }
    old['presets'] = {
        'base': {
            'mcp': [{'server': 'private', 'allow': ['secret']}],
            'tools': ['fetch'],
        },
    }
    old['agents']['a'].update(
        extends='base',
        mcp=[] if empty else [{'server': 'public', 'allow': ['search']}],
        tools=[] if empty else ['websearch'],
    )
    legacy = cast(dict[str, Any], _v013_expand_presets(deepcopy(old)))
    assert [ref['server'] for ref in legacy['agents']['a']['mcp']] == (
        ['private'] if empty else ['private', 'public']
    )
    assert [ref['name'] for ref in legacy['agents']['a']['tools']] == (
        ['fetch'] if empty else ['fetch', 'websearch']
    )
    new = upgrade_config(old)
    current = cast(dict[str, Any], _expand_presets(deepcopy(new)))
    assert set(current['agents']['a']['mcp']) == {
        ref['server'] for ref in legacy['agents']['a']['mcp']
    }
    assert [ref['name'] for ref in current['agents']['a']['tools']] == (
        ['fetch'] if empty else ['fetch', 'websearch']
    )
    verify_equivalence(old, new)


def test_mcp_hoisting_keeps_each_consumer_scope_without_includes() -> None:
    old = document()
    old['mcp_servers'] = {'memory': {'transport': 'http', 'url': 'https://memory.test'}}
    old['agents']['a']['mcp'] = [{'server': 'memory', 'inject': {'user': 'alice'}}]
    old['agents']['b'] = {
        'description': 'b',
        'instructions': 'Help',
        'mcp': [{'server': 'memory'}],
    }
    new = upgrade_config(old)
    assert 'inject' not in new['mcp_servers']['memory']
    assert new['agents']['a']['mcp']['memory']['inject'] == {'user': 'alice'}
    assert new['agents']['b']['mcp']['memory'] == {}


def test_oracle_lists_every_difference_instead_of_only_the_first() -> None:
    old = document()
    new = upgrade_config(old)
    new['agents']['a'].update(max_iterations=20, tool_timeout=120)
    with pytest.raises(ConfigError) as error:
        verify_equivalence(old, new)
    assert 'agents.a.budget.max_iterations' in str(error.value)
    assert 'agents.a.budget.tool_timeout' in str(error.value)


def test_schema_defaults_are_used_for_the_new_projection() -> None:
    from typing import Annotated

    from pydantic import Field, RootModel

    from app.core.config.registry import SectionRegistry, SectionSpec
    from app.features.agents.config import DEFAULTS, AgentConfig

    class ChangedAgent(AgentConfig):
        claim_timeout: Annotated[float, Field()] = 90.0

    class ChangedAgents(RootModel[dict[str, ChangedAgent]]):
        pass

    sections = SectionRegistry((SectionSpec('agents', ChangedAgents), DEFAULTS))
    old = rich_document()
    old['agents']['a']['runtime'].pop('claim_timeout')
    new = upgrade_config(old)
    with pytest.raises(
        ConfigError,
        match=r'agents.a.chain\[0\].claim_timeout: old=45.*new=90',
    ):
        verify_equivalence(old, new, registry=sections)


def test_runtime_compression_keeps_nondefault_budgets_even_if_current_agents_override_them() -> (
    None
):
    from app.core.config.upgrade_oracle import compress_runtime_defaults

    old = document()
    old['defaults'].update(max_iterations=20, turn_timeout=800)
    old['agents']['a'].update(max_iterations=40, turn_timeout=1000)
    new = upgrade_config(old)
    compact = compress_runtime_defaults(new, registry())
    defaults = compact['defaults']
    assert isinstance(defaults, dict)
    assert defaults['max_iterations'] == 20
    assert defaults['turn_timeout'] == 800
    verify_equivalence(old, compact)


def test_v013_normalization_canonicalizes_version_aliases_providers_and_shorthands() -> (
    None
):
    old = document()
    old['version'] = 2
    old['providers']['p'] = {
        'kind': 'openai',
        'api_key': '${SYNTHETIC_KEY}',
        'models': ['claude-sonnet-5'],
        'capabilities': {'vision': ['claude-sonnet-5']},
    }
    old['providers']['judge'] = {
        'kind': 'decision',
        'protocol': 'typesafe',
        'base_url': 'https://judge.test',
        'api_key': '${JUDGE_KEY}',
        'models': ['judge'],
    }
    old['defaults']['model'] = 'claude-sonnet-5'
    old['mcp'] = {
        'notes': {
            'transport': 'http',
            'url': 'https://notes.test',
            'auth': '${NOTES_KEY}',
        },
    }
    old['presets'] = {
        'base': {
            'instructions': {'file': 'prompts/help.md'},
            'mcp': [{'server': 'notes', 'allow': ['recall']}],
            'tools': [{'name': 'fetch', 'defaults': {'max_chars': 8}}],
        },
    }
    old['agents']['a'].pop('instructions')
    old['agents']['a']['extends'] = 'base'
    before = deepcopy(old)
    new = upgrade_config(old)
    assert old == before
    assert new['version'] == 2
    assert 'mcp' not in new
    assert new['mcp_servers'] == {'notes': {**old['mcp']['notes'], 'allow': ['recall']}}
    assert new['providers']['p']['adapter'] == 'openai'
    assert new['providers']['p']['models']['claude-sonnet-5'] == {
        'documents': False,
        'cache': False,
    }
    assert new['providers']['judge'] == {
        'type': 'decision',
        'adapter': 'typesafe',
        'url': 'https://judge.test',
        'api_key': '${JUDGE_KEY}',
        'models': ['judge'],
    }
    assert 'capabilities' not in new['providers']['p']
    assert 'kind' not in new['providers']['p']
    expanded = cast(dict[str, Any], _expand_presets(deepcopy(new)))
    assert expanded['agents']['a']['instructions_file'] == 'prompts/help.md'
    assert expanded['agents']['a']['tools'] == [
        {'name': 'fetch', 'params': {'max_chars': 8}},
    ]
    verify_equivalence(old, new)


@pytest.mark.parametrize('version', [1, 2])
def test_old_oracle_accepts_both_versions_and_normalizes_mcp_alias(
    version: int,
) -> None:
    old = document()
    old['version'] = version
    old['mcp'] = {'notes': {'transport': 'http', 'url': 'https://notes.test'}}
    old['agents']['a']['mcp'] = [{'server': 'notes', 'allow': ['recall']}]
    canonical = deepcopy(old)
    canonical['mcp_servers'] = canonical.pop('mcp')
    canonical.pop('version')
    new = upgrade_config(canonical)
    verify_equivalence(old, new)


@pytest.mark.parametrize('invalid', [{'version': 3}, {'mcp': {}, 'mcp_servers': {}}])
def test_v013_normalization_rejects_invalid_version_or_conflicting_alias(
    invalid: dict[str, Any],
) -> None:
    old = document()
    old.update(invalid)
    message = (
        'unsupported config version'
        if 'version' in invalid
        else 'cannot specify both mcp and mcp_servers'
    )
    with pytest.raises(ConfigError, match=message):
        upgrade_config(old)


@pytest.mark.parametrize('nested', [False, True])
def test_agent_preserves_effective_keyed_lists_merged_through_presets(
    nested: bool,
) -> None:
    old = document()
    old['mcp_servers'] = {
        name: {'transport': 'http', 'url': f'https://{name}.test'}
        for name in ('private', 'public')
    }
    old['presets'] = {
        'base': {
            'tools': ['fetch', 'read_document'],
            'mcp': [{'server': 'private', 'allow': ['secret']}],
            'hooks': ['first'],
        },
        'extra': {
            'tools': ['write_document'],
            'mcp': [{'server': 'public', 'allow': ['search']}],
            'hooks': ['second'],
        },
    }
    if nested:
        cast(dict[str, Any], old['presets']['extra'])['extends'] = 'base'
        old['agents']['a']['extends'] = 'extra'
    else:
        old['agents']['a']['extends'] = ['base', 'extra']
    new = upgrade_config(old)
    expanded = cast(dict[str, Any], _expand_presets(deepcopy(new)))
    agent = expanded['agents']['a']
    assert [tool['name'] for tool in agent['tools']] == [
        'fetch',
        'read_document',
        'write_document',
    ]
    assert set(agent['mcp']) == {'private', 'public'}
    assert expanded['agents']['a']['hooks'] == ['first', 'second']
    verify_equivalence(old, new)


@pytest.mark.parametrize('kind', ['runs', 'schedules'])
@pytest.mark.parametrize('declared', [False, True])
def test_legacy_implicit_executor_permissions_stay_empty(
    kind: str,
    declared: bool,
    tmp_path: Path,
) -> None:
    from app.core.config.upgrade_oracle import project_legacy

    old = document()
    old['agents']['a']['tools'] = [kind]
    if declared:
        old['tools'] = {kind: {'kind': kind}}
    before = project_legacy(old)
    assert before['permissions'] == {f'tools.{kind}': []}
    new = upgrade_config(old)
    assert new['tools'][kind] == {'kind': kind, 'executors': []}
    verify_equivalence(old, new, registry=registry())
    path = tmp_path / 'current.yaml'
    path.write_text(yaml.safe_dump(new))
    tool = load_config(path, registry()).sections['tools'].model_dump(mode='json')[kind]
    assert tool['executors'] == []
    new['tools'][kind].pop('executors')
    with pytest.raises(ConfigError, match=rf'permissions.tools.{kind}'):
        verify_equivalence(old, new)


def test_legacy_api_key_runs_permissions_default_to_empty() -> None:
    old = document()
    old['api_keys'] = {
        'key': {'token': '${SYNTHETIC_KEY}', 'agents': ['a'], 'runs': {}},
    }
    new = upgrade_config(old)
    assert new['api_keys']['key']['runs'] == {'executors': []}
    verify_equivalence(old, new)
    new['api_keys']['key']['runs'].pop('executors')
    with pytest.raises(ConfigError, match=r'permissions.api_keys.key'):
        verify_equivalence(old, new)


def test_unchanged_collection_inheritance_stays_in_the_preset() -> None:
    old = document()
    old['presets'] = {
        'base': {'tools': ['fetch'], 'mcp': [{'server': 'notes', 'allow': ['recall']}]},
    }
    old['mcp_servers'] = {'notes': {'transport': 'http', 'url': 'https://notes.test'}}
    old['agents']['a']['extends'] = 'base'
    new = upgrade_config(old)
    assert 'tools' not in new['agents']['a']
    assert 'mcp' not in new['agents']['a']
    verify_equivalence(old, new)


@pytest.mark.parametrize(('field', 'value'), [('allow', []), ('max_concurrency', 9)])
def test_disabled_vault_subagents_keep_inline_delegation_limits(
    field: str,
    value: object,
) -> None:
    old = document()
    old['agents']['a']['subagents'] = {
        'enabled': False,
        'allow': ['one'],
        'max_concurrency': 2,
        'definitions': {
            name: {'description': name, 'instructions': 'Help'}
            for name in ('one', 'two')
        },
    }
    new = upgrade_config(old)
    new['agents']['a']['subagents'][field] = value
    with pytest.raises(ConfigError, match='inline_delegation'):
        verify_equivalence(old, new, registry=registry())


@pytest.mark.parametrize('field', ['agents', 'deny'])
def test_api_key_access_without_router_is_projected(field: str) -> None:
    old = document()
    old['agents']['b'] = {'description': 'b', 'instructions': 'Help'}
    old['api_keys'] = {
        'client': {
            'token': '${CLIENT_TOKEN}',
            'agents': ['a'],
            'tools': {'deny': ['fetch']},
        },
    }
    new = upgrade_config(old)
    if field == 'agents':
        new['api_keys']['client']['agents'] = ['a', 'b']
    else:
        new['api_keys']['client']['tools']['deny'] = []
    with pytest.raises(ConfigError, match=r'api_access.client'):
        verify_equivalence(old, new, registry=registry())


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('adapter', 'anthropic'),
        ('base_url', 'https://other.test/v1'),
        ('api_key', '${OTHER_KEY}'),
    ],
)
def test_referenced_provider_connections_are_projected(field: str, value: str) -> None:
    old = document()
    new = upgrade_config(old)
    new['providers']['p'][field] = value
    with pytest.raises(ConfigError, match=r'connections.p'):
        verify_equivalence(old, new, registry=registry())


def test_provider_secret_literals_are_compared_without_echoing_them() -> None:
    old = document()
    old['providers']['p']['api_key'] = 'first-synthetic-credential'
    new = upgrade_config(old)
    new['providers']['p']['api_key'] = 'second-synthetic-credential'
    with pytest.raises(ConfigError) as error:
        verify_equivalence(old, new, registry=registry())
    report = str(error.value)
    assert 'connections.p.api_key' in report
    assert '<redacted>' in report
    assert 'first-synthetic-credential' not in report
    assert 'second-synthetic-credential' not in report


def test_runner_only_chain_cannot_discard_its_compaction_model() -> None:
    old = document()
    old['providers']['p']['models'].append('other')
    old['runners'] = {
        'box': {'token': '${RUNNER_KEY}', 'executors': ['box/codex/main']},
    }
    old['agents']['a'].update(
        model='other',
        runtime={'kind': 'runner', 'executors': ['box/codex/main']},
    )
    with pytest.raises(ConfigError) as error:
        upgrade_config(old)
    report = str(error.value)
    assert 'agents.a.compaction_model' in report
    assert 'add an API entry to use or change defaults.model' in report


def test_runner_only_chain_keeps_inherited_default_compaction_model() -> None:
    old = document()
    old['runners'] = {
        'box': {'token': '${RUNNER_KEY}', 'executors': ['box/codex/main']},
    }
    old['agents']['a']['runtime'] = {'kind': 'runner', 'executors': ['box/codex/main']}
    new = upgrade_config(old)
    assert new['agents']['a']['use'] == ['box/codex/main']
    verify_equivalence(old, new, registry=registry())


def test_library_subagent_models_use_declared_provider_capabilities(
    tmp_path: Path,
) -> None:
    from app.core.config.llm import ProviderConfig
    from lib.llm import ProviderConfig as RuntimeProviderConfig

    old = document()
    old['providers']['p']['models'].append('child')
    old['assets'] = {
        'sources': {'default': {'kind': 'filesystem', 'root': str(tmp_path)}},
    }
    old['agents']['a']['subagents'] = {'enabled': True}
    new = upgrade_config(old)
    before = ProviderConfig.model_validate_json(json.dumps(new['providers']['p']))
    client = RuntimeProviderConfig(
        name='p',
        adapter=before.adapter,
        api_key=before.api_key,
        models=tuple(before.models or {}),
        overrides=before.models or {},
    )
    assert not client.caches('child')
    new['providers']['p']['models']['child']['cache'] = True
    after = ProviderConfig.model_validate_json(json.dumps(new['providers']['p']))
    changed = RuntimeProviderConfig(
        name='p',
        adapter=after.adapter,
        api_key=after.api_key,
        models=tuple(after.models or {}),
        overrides=after.models or {},
    )
    assert changed.caches('child')
    with pytest.raises(ConfigError, match=r'capabilities.p/child.cache'):
        verify_equivalence(old, new, registry=registry())


_SCALAR_VALUES = (
    False,
    True,
    0,
    1,
    0.0,
    -0.0,
    1.0,
    '0',
    '1',
    None,
    1e3,
    1000.0,
    2**100 + 1,
    float(2**100 + 1),
    float('nan'),
    float('inf'),
    float('-inf'),
)


@pytest.mark.parametrize('before', _SCALAR_VALUES)
@pytest.mark.parametrize('after', _SCALAR_VALUES)
def test_projection_compares_scalar_values_with_their_json_types(
    before: object,
    after: object,
) -> None:
    from pydantic import JsonValue

    from app.core.config.equivalence import same_value
    from app.core.config.upgrade_oracle import compare_projections

    for stringify in (False, True):
        expected = type(before) is type(after) and (
            str(before) == str(after)
            if stringify
            else json.dumps(before) == json.dumps(after)
        )
        assert same_value(before, after, stringify=stringify) == expected
    old = dict[str, JsonValue]()
    new = dict[str, JsonValue]()
    old['section'] = [{'value': cast(JsonValue, before)}]
    new['section'] = [{'value': cast(JsonValue, after)}]
    if type(before) is type(after) and json.dumps(before) == json.dumps(after):
        compare_projections(old, new)
    else:
        with pytest.raises(ConfigError, match=r'section\[0\].value'):
            compare_projections(old, new)


def test_subagent_timeout_uses_its_runtime_float_type_in_both_projections() -> None:
    from app.core.config.upgrade_oracle import project_current, project_legacy

    old = rich_document()
    old['agents']['a']['subagents']['definitions']['child']['turn_timeout'] = 30
    new = upgrade_config(old)
    sections = registry()
    verify_equivalence(old, new, registry=sections)
    for projection in (
        project_legacy(converter._v013_normalize_v2(deepcopy(old)), registry=sections),
        project_current(new, registry=sections),
    ):
        timeout = cast(dict[str, Any], projection)['agents']['a']['assets'][
            'definitions'
        ]['child']['turn_timeout']
        assert type(timeout) is float
        assert timeout == 30.0


_V013_GLOBS = {
    'skill': 'Agents/skills/**/SKILL.md',
    'command': 'Agents/commands/*.md',
    'subagent': 'Agents/agents/*/PROMPT.md',
}


def _spare(source: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    old = rich_document()
    old['assets'] = {'sources': {'spare': dict(source)}}
    return old, upgrade_config(old)


def test_a_filesystem_source_keeps_the_v013_paths() -> None:
    old, new = _spare({'kind': 'filesystem', 'root': 'assets'})
    converted = new['assets']['sources']['spare']
    assert converted['globs'] == _V013_GLOBS
    assert converted['brief_path'] == 'Agents/AGENTS.md'
    assert migration_notes(old) == ()
    for field in ('globs', 'brief_path'):
        broken = deepcopy(new)
        del broken['assets']['sources']['spare'][field]
        with pytest.raises(ConfigError, match='asset_sources'):
            verify_equivalence(old, broken)


def test_implicit_mcp_paths_move_to_the_private_channel_and_say_so() -> None:
    old, new = _spare({'kind': 'mcp', 'server': 'memory'})
    converted = new['assets']['sources']['spare']
    assert converted['globs']['command'] == 'Agents/@/commands/*.md'
    assert converted['brief_path'] == 'Agents/@/AGENTS.md'
    notes = '\n'.join(migration_notes(old))
    assert 'muninn-private-channel' in notes
    assert 'assets.sources.spare.brief_path' in notes
    assert 'Agents/commands/*.md -> Agents/@/commands/*.md' in notes
    converted['globs']['command'] = 'Agents/commands/*.md'
    with pytest.raises(ConfigError, match='asset_sources'):
        verify_equivalence(old, new)


def test_explicit_v013_paths_stay_and_are_warned_about() -> None:
    old, new = _spare(
        {'kind': 'mcp', 'server': 'memory', 'globs': dict(_V013_GLOBS)},
    )
    assert new['assets']['sources']['spare']['globs'] == _V013_GLOBS
    notes = migration_notes(old)
    warnings = [note for note in notes if note.startswith('warning:')]
    assert len(warnings) == 3
    assert not any('-> Agents/@/commands' in note for note in notes)
    new['assets']['sources']['spare']['globs']['command'] = 'Agents/@/commands/*.md'
    with pytest.raises(ConfigError, match='asset_sources'):
        verify_equivalence(old, new)


def test_a_shared_channel_path_is_not_warned_about() -> None:
    old, _ = _spare(
        {'kind': 'mcp', 'server': 'memory', 'globs': {'command': 'Agents/x/*.md'}},
    )
    assert not any(note.startswith('warning:') for note in migration_notes(old))
