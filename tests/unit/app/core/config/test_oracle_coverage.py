import sys
from copy import deepcopy
from typing import Any, cast

import pytest
from pydantic import Field, JsonValue, create_model

from app.core.config.exceptions import ConfigError
from app.core.config.registry import SectionRegistry, SectionSpec
from app.core.config.upgrade import (
    _v013_normalize_v2,
    compare_projections,
    project_current,
    project_legacy,
    verify_equivalence,
)
from app.core.config.upgrade_oracle import FIELD_COVERAGE

_DEFAULT_VERIFY_EQUIVALENCE = verify_equivalence
_LEGACY_PROJECTIONS = dict[tuple[int, int], dict[str, Any]]()
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_upgrade import document, upgrade_config


def inventory(sections: SectionRegistry) -> set[str]:
    result = set[str]()
    for spec in sections:
        schema = spec.resolved.model_json_schema()
        result.add(spec.key)
        for name, node in [
            (schema.get('title', spec.resolved.__name__), schema),
            *schema.get('$defs', {}).items(),
        ]:
            result.update(
                f'{spec.key}.{name}.{field}' for field in node.get('properties', {})
            )
    if 'providers' in sections:
        schema = sections.specs['providers'].resolved.model_json_schema()
        pending = list[object]([schema])
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                names = node.get('propertyNames')
                if isinstance(names, dict):
                    result.update(
                        f'providers.CapabilityOverrides.{field}'
                        for field in names.get('enum', [])
                    )
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
    return result


def test_every_registered_section_and_model_field_has_a_policy() -> None:
    actual = inventory(registry())
    assert actual == {key for key in FIELD_COVERAGE if not key.startswith('syntax.')}
    assert all(
        reason.startswith(('projected: ', 'excluded: ')) and '\n' not in reason
        for reason in FIELD_COVERAGE.values()
    )


def test_a_new_model_field_requires_an_explicit_policy() -> None:
    sections = registry()
    original = sections.specs['defaults']
    extended = create_model(
        'DefaultsConfig',
        __base__=original.resolved,
        new_runtime_field=(int, Field(default=17)),
    )
    modified = SectionRegistry((SectionSpec('defaults', extended),))
    assert inventory(modified) - FIELD_COVERAGE.keys() == {
        'defaults.DefaultsConfig.new_runtime_field',
    }


def resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    return (
        {
            **root['$defs'][schema['$ref'].rsplit('/', 1)[-1]],
            **{key: value for key, value in schema.items() if key != '$ref'},
        }
        if '$ref' in schema
        else schema
    )


def sample(schema: dict[str, Any], root: dict[str, Any]) -> JsonValue:
    node = resolve(schema, root)
    if 'default' in node:
        return deepcopy(node['default'])
    if 'const' in node:
        return cast(JsonValue, node['const'])
    if 'enum' in node:
        return cast(JsonValue, node['enum'][0])
    if choices := node.get('oneOf', node.get('anyOf')):
        return sample(
            next(choice for choice in choices if choice.get('type') != 'null'),
            root,
        )
    if node.get('type') == 'object' or 'properties' in node:
        return {
            key: sample(value, root)
            for key, value in node.get('properties', {}).items()
        }
    if node.get('type') == 'array':
        return []
    if node.get('type') in ('integer', 'number'):
        return max(node.get('minimum', 1), 1)
    if node.get('type') == 'boolean':
        return False
    if node.get('format') in ('uri', 'url'):
        return 'https://synthetic.test'
    return 'synthetic'


def coverage_document(sections: SectionRegistry) -> dict[str, Any]:
    old = document()
    old['defaults'].update(
        max_iterations=12,
        turn_timeout=350,
        max_completion_tokens=8192,
        router_prompt='Route carefully',
        router_instructions='Choose a candidate',
    )
    old['providers']['p'].update(
        models=['chat', 'other', 'child'],
        api_key='${CHAT_KEY}',
        base_url='https://chat.test/v1',
        vision=['chat'],
        documents=['chat'],
        cache_control=['chat'],
    )
    old['providers']['judge'] = {
        'type': 'decision',
        'adapter': 'typesafe',
        'api_key': '${JUDGE_KEY}',
        'models': ['judge', 'alternate'],
        'url': 'https://judge.test',
        'timeout': 3,
    }
    old['runners'] = {
        'box': {
            'token': '${RUNNER_KEY}',
            'executors': ['box/codex/main', 'box/codex/other'],
        },
    }
    old['mcp_servers'] = {
        'notes': {
            'transport': 'http',
            'url': 'https://notes.test',
            'auth': '${NOTES_KEY}',
            'inject': {'tenant': 'shared'},
            'bind': {'user': 'handle'},
        },
    }
    globs = {
        'skill': 'library/**/SKILL.md',
        'command': 'library/*.md',
        'subagent': 'library/*/PROMPT.md',
    }
    documents = {name: f'config/{name}.md' for name in ('permissions', 'hooks', 'mcp')}
    old['assets'] = {
        'max_entries': 256,
        'max_file_bytes': 65536,
        'max_files': 64,
        'max_description': 300,
        'max_descriptions': 12000,
        'sources': {
            'vault': {
                'kind': 'mcp',
                'server': 'notes',
                'list_tool': 'list',
                'read_tool': 'read',
                'read_only_tools': ['search'],
                'globs': globs,
                'brief_path': 'library/BRIEF.md',
                'documents': documents,
                'write_tool': 'write',
                'write_arguments': {
                    'path': 'path',
                    'content': 'content',
                    'expected_version': 'expected_version',
                    'expected_absent': 'expected_absent',
                },
                'scope_key': 'scope',
                'shared_documents': False,
                'command_agent_field': False,
                'inject': {'library': 'shared'},
                'bind': {'scope': 'handle'},
            },
            'disk': {
                'kind': 'filesystem',
                'root': 'assets',
                'globs': globs,
                'documents': documents,
                'shared_documents': False,
                'command_agent_field': False,
            },
        },
    }
    old['skills'] = {
        'source': {'kind': 'filesystem', 'root': 'skills', 'glob': '*.md'},
        'sources': {
            'legacy': {
                'kind': 'mcp',
                'server': 'notes',
                'list_tool': 'list',
                'read_tool': 'read',
                'glob': 'legacy/*.md',
                'inject': {'library': 'legacy'},
                'bind': {'scope': 'handle'},
            },
            'local': {'kind': 'filesystem', 'root': 'local', 'glob': '*.md'},
        },
    }
    tool_schema = sections.specs['tools'].resolved.model_json_schema()
    old['tools'] = {}
    for model in tool_schema['$defs'].values():
        kind = model.get('properties', {}).get('kind', {}).get('const')
        if not kind:
            continue
        tool = cast(dict[str, Any], sample(model, tool_schema))
        if 'api_key' in tool:
            tool['api_key'] = '${TOOL_KEY}'
        if kind == 'speech':
            tool['voice'] = 'alloy'
        if kind in ('images', 'speech'):
            tool['model'] = 'art'
        if kind in ('runs', 'schedules'):
            tool['executors'] = ['box/codex/main']
        old['tools'][kind] = tool
    old['tools']['browser']['endpoint'] = '${BROWSER_ENDPOINT}'
    old['hooks'] = {
        'mcp': {
            'kind': 'mcp',
            'server': 'notes',
            'tool': 'recall',
            'arguments': {'query': 'hello'},
            'bind': {'user': 'handle'},
            'cache_ttl': 20,
        },
        'http': {
            'kind': 'http',
            'url': 'https://hook.test',
            'method': 'POST',
            'headers': {'X-Test': 'synthetic'},
            'bind': {'user': 'handle'},
            'timeout': 30,
        },
        'shell': {
            'kind': 'shell',
            'command': ['echo', 'hello'],
            'inherit_env': ['LANG'],
            'bind': {'SCOPE': 'handle'},
            'timeout': 30,
        },
    }
    agent = old['agents']['a']
    agent.update(
        runtime={
            'kind': 'runner',
            'executors': [{'box/codex/main': 'fast'}],
            'claim_timeout': 45,
        },
        fallback={'kind': 'api'},
        tools=[
            {
                'name': 'runs',
                'params': {'executor': 'box/codex/main'},
                'inject': {'cwd': 'work'},
                'bind': {'chat': 'conversation.chat_id'},
            },
            *[name for name in old['tools'] if name != 'runs'],
        ],
        mcp=[
            {
                'server': 'notes',
                'allow': ['recall', 'search'],
                'delegate': ['recall'],
                'inject': {'agent': 'a'},
                'bind': {'chat': 'conversation.chat_id'},
            },
        ],
        skills={'enabled': True, 'source': 'legacy', 'allow': ['one']},
        commands={'enabled': True, 'source': 'vault', 'allow': ['one']},
        subagents={
            'enabled': True,
            'source': 'vault',
            'allow': ['one'],
            'max_concurrency': 2,
            'definitions': {
                name: {
                    'description': name,
                    'instructions': 'Help',
                    'model': 'child',
                    'tools': ['fetch'],
                    'max_iterations': 5,
                    'max_completion_tokens': 1024,
                    'turn_timeout': 30,
                }
                for name in ('one', 'two')
            },
        },
        brief={
            'enabled': True,
            'source': 'vault',
            'writers': ['writer'],
            'writable': False,
        },
        hooks=['mcp', 'http', 'shell'],
    )
    old['agents']['copy'] = deepcopy(agent)
    old['agents']['b'] = {
        'description': 'b',
        'instructions_file': 'prompts/b.md',
        'model': 'other',
        'skills': {'enabled': True, 'source': 'default'},
    }
    old['agents']['c'] = {
        'description': 'c',
        'instructions': 'Help',
        'skills': {'enabled': True, 'source': 'disk'},
    }
    for name in ('b', 'c'):
        old['agents'][name].update(
            runtime={
                'kind': 'runner',
                'executors': ['box/codex/main'],
                'claim_timeout': 45,
            },
            fallback={'kind': 'api'},
            commands={'enabled': True, 'source': 'vault', 'allow': ['one']},
            subagents={
                'enabled': True,
                'source': 'vault',
                'allow': ['one'],
                'max_concurrency': 2,
            },
            brief={
                'enabled': True,
                'source': 'vault',
                'writers': ['writer'],
                'writable': False,
            },
        )
    old['agents']['default_runner'] = deepcopy(agent)
    old['agents']['default_runner'].pop('fallback')
    decision = {
        'engine': 'decision',
        'provider': 'judge',
        'model': 'judge',
        'fallback': 'a',
        'allowed': ['a', 'b'],
        'history_turns': 3,
        'min_confidence': 0.4,
        'min_margin': 0.1,
    }
    shadow = {
        'engine': 'llm',
        'model': 'chat',
        'fallback': 'a',
        'allowed': ['a', 'b'],
        'shadow': {'provider': 'judge', 'model': 'judge'},
    }
    old['channels'] = {
        name: {
            'kind': 'telegram',
            'token': '${CHANNEL_' + name.upper() + '}',
            'secret_token': '${SECRET_' + name.upper() + '}',
            'webhook_base_url': 'https://webhook.test',
            'agents': ['a', 'b'],
            'agent': 'a',
            'router': router,
        }
        for name, router in [('decision', decision), ('shadow', shadow)]
    }
    old['api_keys'] = {
        name: {
            'token': '${CLIENT_' + name.upper() + '}',
            'agents': ['a', 'b'],
            'agent': 'a',
            'router': deepcopy(router),
            'tools': {'deny': ['fetch']},
            'messages': {'channel': 'decision', 'chat': 'chat'},
            'runs': {'executors': ['box/codex/main']},
        }
        for name, router in [('decision', decision), ('shadow', shadow)]
    }
    old['triggers'] = {
        'generic': {
            'kind': 'generic',
            'token': '${TRIGGER_KEY}',
            'agent': 'a',
            'channel': 'decision',
            'chat': 'chat',
            'as_handle': 'actor',
            'rate_limit_per_min': 30,
            'session': 'shared',
        },
        'github': {
            'kind': 'github',
            'secret': '${GITHUB_KEY}',
            'repository': 'synthetic/repository',
            'events': ['push'],
            'agent': 'a',
            'channel': 'decision',
            'chat': 'chat',
            'as_handle': 'actor',
            'rate_limit_per_min': 30,
            'session': 'shared',
        },
    }
    old['transcription'] = {
        'kind': 'openai',
        'model': 'audio',
        'api_key': '${AUDIO_KEY}',
        'base_url': 'https://audio.test',
        'mode': 'smart',
        'language_codes': ['en'],
    }
    old['limits'] = {
        'max_run_depth': 5,
        'schedule_min_interval': 60,
        'schedule_max_per_conversation': 10,
        'callback_max_ttl': 604800,
        'default_trigger_rate_per_min': 30,
    }
    old['blobs'] = {'retention': {'generated': '30d', 'inbound': '7d'}}
    old['compaction'] = {'summary_prompt': 'Summarize carefully'}
    return old


def locations(
    value: object,
    schema: dict[str, Any],
    root: dict[str, Any],
    section: str,
    path: tuple[str | int, ...],
) -> dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]]:
    result = dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]]()
    node = resolve(schema, root)
    choices = node.get('oneOf', node.get('anyOf'))
    if choices:
        for choice in choices:
            variant = resolve(choice, root)
            if section == 'providers' and isinstance(value, dict):
                expected = (
                    'decision'
                    if variant.get('title') == 'DecisionProviderConfig'
                    else 'llm'
                )
                if value.get('type', 'llm') != expected:
                    continue
            if (
                isinstance(value, str)
                and value.startswith('box/')
                and variant.get('title') == 'ExecutorSelection'
            ):
                for field, prop in variant['properties'].items():
                    result[f'{section}.ExecutorSelection.{field}'] = [
                        ((*path, f'@{field}'), resolve(prop, root)),
                    ]
                continue
            if isinstance(value, dict):
                if any(
                    'const' in field
                    and value.get(key, field.get('default')) != field['const']
                    for key, field in variant.get('properties', {}).items()
                ):
                    continue
                if variant.get('type') not in ('object', None):
                    continue
            elif (isinstance(value, list) and variant.get('type') != 'array') or (
                isinstance(value, str) and variant.get('type') != 'string'
            ):
                continue
            for key, cases in locations(value, choice, root, section, path).items():
                result.setdefault(key, []).extend(cases)
        return result
    if isinstance(value, dict):
        properties = node.get('properties', {})
        name = node.get('title')
        if name == 'ExecutorSelection' and 'executor' not in value and len(value) == 1:
            for field, prop in properties.items():
                result[f'{section}.{name}.{field}'] = [((*path, f'@{field}'), prop)]
            return result
        for field, prop in properties.items():
            result.setdefault(f'{section}.{name}.{field}', []).append(
                ((*path, field), resolve(prop, root)),
            )
            if field in value:
                for key, cases in locations(
                    value[field],
                    prop,
                    root,
                    section,
                    (*path, field),
                ).items():
                    result.setdefault(key, []).extend(cases)
        if isinstance(child := node.get('additionalProperties'), dict):
            for key, item in value.items():
                for identity, cases in locations(
                    item,
                    child,
                    root,
                    section,
                    (*path, key),
                ).items():
                    result.setdefault(identity, []).extend(cases)
    if isinstance(value, list) and isinstance(child := node.get('items'), dict):
        for index, item in enumerate(value):
            for key, cases in locations(
                item,
                child,
                root,
                section,
                (*path, index),
            ).items():
                result.setdefault(key, []).extend(cases)
    return result


@pytest.fixture(scope='module')
def mutation_context() -> tuple[
    SectionRegistry,
    dict[str, Any],
    list[
        tuple[
            dict[str, Any],
            dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]],
        ]
    ],
]:
    sections = registry()
    old = coverage_document(sections)
    cases = list[
        tuple[
            dict[str, Any],
            dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]],
        ]
    ]()
    for profiles in (False, True):
        new = upgrade_config(old, profiles=profiles)
        verify_equivalence(old, new, registry=sections)
        found = dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]]()
        for spec in sections:
            root = spec.resolved.model_json_schema()
            found.update(
                locations(new.get(spec.key, {}), root, root, spec.key, (spec.key,)),
            )
        for flag in ('vision', 'documents', 'cache'):
            found[f'providers.CapabilityOverrides.{flag}'] = list[
                tuple[tuple[str | int, ...], dict[str, Any]]
            ]([(('providers', 'p', 'models', 'chat', flag), {'type': 'boolean'})])
        cases.append((new, found))
    return sections, old, cases


def alternative(value: JsonValue, schema: dict[str, Any], field: str) -> JsonValue:
    if field == 'use':
        return ['p/child']
    if field == 'mcp' and value is None:
        return {'notes': {'allow': ['search'], 'delegate': []}}
    if field == 'shadow' and value is None:
        return {'model': 'judge/alternate'}
    if field == 'skills' and value is None:
        return {'source': 'vault', 'allow': ['one']}
    if field == 'definitions' and value is None:
        return {
            'one': {
                'description': 'New child',
                'instructions': 'Help',
                'model': 'p/child',
            },
        }
    if field == 'effort':
        return 'high' if value != 'high' else 'low'
    if field == 'locale':
        return 'ja'
    if field == 'time_zone':
        return 'Asia/Tokyo'
    if field == 'model':
        return (
            ('p/other' if value != 'p/other' else 'p/chat')
            if isinstance(value, str) and '/' in value
            else 'other-model'
        )
    if field == 'executor':
        return 'box/codex/other'
    if field in (
        'allow',
        'delegate',
        'agents',
        'tools',
        'hooks',
        'events',
        'writers',
        'language_codes',
        'inherit_env',
        'command',
        'deny',
        'executors',
        'use',
        'assets',
    ) and isinstance(value, list):
        return value[:-1] if value else ['fetch']
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return (
            value - 1
            if value >= schema.get('maximum', float('inf'))
            else value + (0.1 if schema.get('maximum') == 1 else 1)
        )
    if isinstance(value, str):
        if 'enum' in schema:
            return next(
                (item for item in schema['enum'] if item != value),
                value + '-changed',
            )
        if value.startswith('${'):
            return '${MUTATED_REFERENCE}'
        if value.startswith('https://'):
            return 'https://changed.test'
        if field == 'bind':
            return 'handle'
        return value + '-changed'
    if isinstance(value, list):
        return [] if value else ['changed']
    if isinstance(value, dict):
        if value:
            return {}
        return {'probe': 'handle' if field == 'bind' else 'changed'}
    if field in ('base_url', 'url', 'webhook_base_url'):
        return 'https://changed.test'
    if 'default' in schema and schema['default'] is not None:
        return alternative(schema['default'], schema, field)
    if field in (
        'max_iterations',
        'max_completion_tokens',
        'turn_timeout',
        'tool_timeout',
        'claim_timeout',
        'cache_ttl',
        'max_concurrency',
    ):
        return 7
    if field in ('min_confidence', 'min_margin'):
        return 0.7
    if field in ('allow', 'delegate', 'deny'):
        return ['recall']
    if field in ('inject', 'bind', 'params'):
        return {'probe': 'handle' if field == 'bind' else 'changed'}
    return 'changed'


PROJECTED_FIELDS = sorted(
    key
    for key, policy in FIELD_COVERAGE.items()
    if policy.startswith('projected:') and key.count('.') >= 2
)


@pytest.mark.parametrize('identity', PROJECTED_FIELDS)
def test_each_projected_field_rejects_a_mutated_converted_config(
    identity: str,
    mutation_context: tuple[
        SectionRegistry,
        dict[str, Any],
        list[
            tuple[
                dict[str, Any],
                dict[str, list[tuple[tuple[str | int, ...], dict[str, Any]]]],
            ]
        ],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sections, old, configurations = mutation_context
    # Codec installation does not affect whether changing the speech vendor preserves behavior.
    monkeypatch.setattr(
        'app.features.tools.speech.config.opus_encoder',
        lambda: 'opusenc',
    )
    candidates = [
        (new, path, schema)
        for new, found in configurations
        for path, schema in found.get(identity, [])
    ]
    assert candidates, f'No active synthetic fixture for {identity}'
    errors = []
    for original, path, schema in candidates:
        new = deepcopy(original)
        parent = cast(Any, new)
        for key in path[:-1]:
            parent = parent[key]
        field = str(path[-1])
        if field.startswith('@') and isinstance(parent, str):
            container = cast(Any, new)
            for key in path[:-2]:
                container = container[key]
            container[path[-2]] = (
                'box/codex/other' if field == '@executor' else {parent: 'changed'}
            )
        elif field == '@executor':
            name, value = next(iter(parent.items()))
            parent.clear()
            parent['box/codex/other'] = value
        elif field == '@model':
            name = next(iter(parent))
            parent[name] = 'changed'
        elif field == 'kind' and path[0] == 'tools':
            kind = 'fetch' if parent[field] != 'fetch' else 'read_document'
            parent.clear()
            parent['kind'] = kind
        elif identity == 'agents.MCPRef.allow':
            parent['allow'] = ['recall']
        elif identity == 'agents.MCPRef.delegate':
            parent['delegate'] = ['search']
        elif identity == 'agents.ToolRef.name':
            parent['name'] = 'fetch'
        else:
            parent[path[-1]] = alternative(
                parent.get(path[-1]) if isinstance(parent, dict) else parent[path[-1]],
                schema,
                field,
            )
        try:
            if verify_equivalence is _DEFAULT_VERIFY_EQUIVALENCE:
                cache_key = (id(old), id(sections))
                expected = _LEGACY_PROJECTIONS.get(cache_key)
                if expected is None:
                    expected = project_legacy(
                        _v013_normalize_v2(deepcopy(old)),
                        registry=sections,
                    )
                    _LEGACY_PROJECTIONS[cache_key] = expected
                compare_projections(expected, project_current(new, registry=sections))
            else:
                verify_equivalence(old, new, registry=sections)
        except ConfigError as error:
            if str(error).startswith('upgrade changes runtime behavior:'):
                continue
            errors.append(f'{path}: {error}')
        except ValueError as error:
            errors.append(f'{path}: {error}')
        else:
            errors.append(f'{path}: mutation was accepted')
    assert not errors, (
        f'{identity}: mutations escaped projection or only failed type validation: {errors}',
    )


def test_mutation_check_does_not_stop_after_the_first_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = list[int]()

    def first_only(*_args: object, **_kwargs: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise ConfigError('upgrade changes runtime behavior: first candidate')

    monkeypatch.setattr(sys.modules[__name__], 'verify_equivalence', first_only)
    context = cast(
        Any,
        (
            SectionRegistry(),
            {},
            [
                (
                    {'one': 1, 'two': 2},
                    {
                        'probe.Config.value': [
                            (('one',), {'type': 'integer'}),
                            (('two',), {'type': 'integer'}),
                        ],
                    },
                ),
            ],
        ),
    )
    with pytest.raises(AssertionError):
        test_each_projected_field_rejects_a_mutated_converted_config(
            'probe.Config.value',
            context,
            monkeypatch,
        )
    assert len(calls) == 2
