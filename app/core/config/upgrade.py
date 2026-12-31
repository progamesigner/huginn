import copy
import json
import re
from collections.abc import Iterator
from typing import cast

from pydantic import JsonValue, TypeAdapter, ValidationError

from app.contracts.runs import EXECUTOR_PATTERN
from lib.llm.catalog import model_capabilities

from .exceptions import ConfigError, InvalidConfigError
from .loader import (
    _expand_presets,
    _merge_hooks,
    _normalize_agent_shorthands,
    _normalize_provider,
)
from .registry import SectionRegistry
from .types import DurationSeconds
from .upgrade_oracle import (
    compare_projections,
    private_channel_notes,
    project_current,
    project_legacy,
)
from .variables import consolidate_variables

type Document = dict[str, JsonValue]


def _mapping(value: JsonValue, path: str) -> Document:
    if not isinstance(value, dict):
        raise InvalidConfigError(f'{path}: expected a mapping')
    return value


def _section(data: Document, name: str) -> Document:
    return _mapping(data.get(name, {}), name)


def _agents(data: Document) -> Iterator[tuple[str, Document]]:
    for section in ('presets', 'agents'):
        for name, value in _section(data, section).items():
            path = f'{section}.{name}'
            yield path, _mapping(value, path)


def _nodes(
    value: JsonValue,
    path: str = 'config',
    ancestors: tuple[int, ...] = (),
) -> Iterator[tuple[str, JsonValue]]:
    if isinstance(value, (dict, list)):
        if id(value) in ancestors:
            raise InvalidConfigError(f'{path}: cyclic YAML aliases cannot be converted')
        ancestors = (*ancestors, id(value))
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise InvalidConfigError(f'{path}: expected a YAML scalar, list or mapping')
    yield path, value
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidConfigError(f'{path}: mapping keys must be strings')
            yield from _nodes(item, f'{path}.{key}', ancestors)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _nodes(item, f'{path}[{index}]', ancestors)


def leaf_count(value: JsonValue) -> int:
    return sum(
        1 for _, node in _nodes(value) if not isinstance(node, (dict, list)) or not node
    )


# Preset expansion from 9614a33 is frozen independently of the current loader.
def _v013_merge_keyed_list(
    base_list: list[JsonValue],
    override_list: list[JsonValue],
    key_field: str | None,
) -> list[JsonValue]:
    if key_field is None:
        return _merge_hooks(base_list, override_list)
    ordered_keys = list[str]()
    by_key = dict[str, JsonValue]()
    unkeyed = list[JsonValue]()
    for item in (*base_list, *override_list):
        if isinstance(item, dict) and isinstance(item.get(key_field), str):
            name = cast(str, item[key_field])
            if name not in by_key:
                ordered_keys.append(name)
            by_key[name] = copy.deepcopy(item)
        elif isinstance(item, str) and key_field == 'name':
            if item not in by_key:
                ordered_keys.append(item)
            by_key[item] = {'name': item}
        else:
            unkeyed.append(copy.deepcopy(item))
    return [by_key[k] for k in ordered_keys] + unkeyed


def _v013_merge_agent_dict(
    base: dict[str, JsonValue],
    override: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    result = copy.deepcopy(base)
    keyed = {'tools': 'name', 'mcp': 'server', 'hooks': None}
    for key, value in override.items():
        if key == 'extends':
            continue
        if (
            key in keyed
            and isinstance(result.get(key), list)
            and isinstance(value, list)
        ):
            result[key] = _v013_merge_keyed_list(
                cast(list[JsonValue], result[key]),
                value,
                keyed[key],
            )
        elif isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _v013_merge_agent_dict(
                cast(dict[str, JsonValue], result[key]),
                value,
            )
        else:
            result[key] = copy.deepcopy(value)
    return result


def _v013_expand_presets(resolved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _expand_presets(
        resolved,
        merge=_v013_merge_agent_dict,
        shorthands=_v013_normalize_agent_shorthands,
        validate_vars=False,
    )


def _v013_normalize_provider(entry: JsonValue) -> JsonValue:
    normalized = _normalize_provider(entry)
    if not isinstance(normalized, dict):
        return normalized
    if isinstance(caps := normalized.pop('capabilities', None), dict):
        for field in ('vision', 'documents', 'cache_control'):
            if field in caps and field not in normalized:
                normalized[field] = caps[field]
    return normalized


def _v013_normalize_sections(resolved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    data = dict(resolved)
    version = data.pop('version', 1)
    if version not in (1, 2):
        raise InvalidConfigError(
            f'unsupported config version {version!r}; expected 1 or 2',
        )
    if 'mcp' in data:
        if 'mcp_servers' in data:
            raise InvalidConfigError('cannot specify both mcp and mcp_servers')
        data['mcp_servers'] = data.pop('mcp')
    if isinstance(providers := data.get('providers'), dict):
        data['providers'] = {
            name: _v013_normalize_provider(entry) for name, entry in providers.items()
        }
    return data


def _v013_normalize_v2(resolved: Document) -> Document:
    return _v013_expand_presets(_v013_normalize_sections(resolved))


def _v013_normalize_runtime(runtime: JsonValue) -> JsonValue:
    if not isinstance(runtime, dict):
        return runtime
    data = copy.deepcopy(runtime)
    if 'executor' in data and 'executors' not in data:
        data['executors'] = [data.pop('executor')]
    return data


def _v013_normalize_agent_shorthands(
    body: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    out = _normalize_agent_shorthands(body)
    if 'runtime' in out:
        out['runtime'] = _v013_normalize_runtime(out['runtime'])
    if 'fallback' in out:
        out['fallback'] = _v013_normalize_runtime(out['fallback'])
    return out


def upgrade_values(document: Document) -> Document:
    def convert(value: JsonValue, path: str) -> JsonValue:
        if isinstance(value, dict):
            if value.keys() == {'value_from'}:
                reference = _mapping(value['value_from'], f'{path}.value_from')
                if reference.keys() == {'env'}:
                    name = reference['env']
                    if not isinstance(name, str) or not re.fullmatch(
                        r'[A-Za-z_][A-Za-z0-9_]*',
                        name,
                    ):
                        raise InvalidConfigError(
                            f'{path}.value_from.env: invalid environment variable name',
                        )
                    return '${' + name + '}'
                if reference.keys() != {'file'} or not isinstance(
                    reference['file'],
                    str,
                ):
                    raise InvalidConfigError(f'{path}.value_from: expected env or file')
            return {key: convert(item, f'{path}.{key}') for key, item in value.items()}
        if isinstance(value, list):
            return [
                convert(item, f'{path}[{index}]') for index, item in enumerate(value)
            ]
        return value

    return _mapping(convert(document, 'config'), 'config')


def _qualify(
    model: JsonValue,
    provider: JsonValue,
    providers: Document,
    path: str,
    *,
    decision: bool = False,
) -> str:
    if not isinstance(model, str) or not model:
        raise InvalidConfigError(f'{path}.model: expected a non-empty model name')
    if provider is not None:
        if not isinstance(provider, str) or not provider:
            raise InvalidConfigError(
                f'{path}.provider: expected a non-empty provider name',
            )
        return f'{provider}/{model}'
    owners = []
    for name, value in providers.items():
        config = _mapping(value, f'providers.{name}')
        if (config.get('type', config.get('kind')) == 'decision') != decision:
            continue
        models = config.get('models', [])
        if not isinstance(models, (list, dict)):
            raise InvalidConfigError(
                f'providers.{name}.models: expected a list or mapping',
            )
        if model in models:
            owners.append(name)
    owner, separator, name = model.partition('/')
    if not owners and separator and owner in providers:
        existing = _mapping(providers[owner], f'providers.{owner}')
        configured = existing.get('models', [])
        if isinstance(configured, (list, dict)) and name in configured:
            return model
    if len(owners) != 1:
        raise InvalidConfigError(
            f'{path}.model: {model!r} has {len(owners)} possible providers; set provider explicitly',
        )
    return f'{owners[0]}/{model}'


def _execution_presets(data: Document) -> set[str]:
    presets = _section(data, 'presets')
    execution = {
        name
        for name, value in presets.items()
        if isinstance(value, dict)
        and any(key in value for key in ('provider', 'model', 'runtime', 'fallback'))
    }
    while True:
        inherited = set[str]()
        for name, value in presets.items():
            if not isinstance(value, dict):
                continue
            extends = value.get('extends', [])
            references = [extends] if isinstance(extends, str) else extends
            if isinstance(references, list) and any(
                reference in execution
                for reference in references
                if isinstance(reference, str)
            ):
                inherited.add(name)
        if inherited <= execution:
            return execution
        execution.update(inherited)


def upgrade_models(document: Document) -> Document:
    data = copy.deepcopy(document)
    providers = _section(data, 'providers')
    defaults = _section(data, 'defaults')
    default_model = defaults.get('model')
    default_provider = defaults.get('provider')
    execution_presets = _execution_presets(data)

    def convert(
        node: Document,
        path: str,
        inherited: str | None = None,
        *,
        decision: bool = False,
    ) -> str | None:
        if node.get('model') is None and node.get('provider') is None:
            node.pop('provider', None)
            if 'model' in node and inherited is not None:
                node['model'] = inherited
            return inherited
        model = node.get('model')
        provider = node.get('provider')
        if model is None and inherited is not None:
            owner, _, model = inherited.partition('/')
            provider = provider or owner
        selected = _qualify(model, provider, providers, path, decision=decision)
        node['model'] = selected
        node.pop('provider', None)
        return selected

    default = None
    if default_model is not None or default_provider is not None:
        default = convert(defaults, 'defaults')
    for path, agent in _agents(data):
        extends = agent.get('extends', [])
        references = [extends] if isinstance(extends, str) else extends
        if not isinstance(references, list) or not all(
            isinstance(reference, str) for reference in references
        ):
            raise InvalidConfigError(
                f'{path}.extends: expected a preset name or list of names',
            )
        inherited_execution = any(
            reference in execution_presets or reference not in _section(data, 'presets')
            for reference in references
        )
        if inherited_execution and any(
            key in agent for key in ('provider', 'model', 'runtime', 'fallback')
        ):
            raise InvalidConfigError(
                f'{path}.extends: expand legacy execution overrides before upgrading',
            )
        runtime_source = agent.get('runtime')
        runtime_field = (
            'provider'
            if isinstance(runtime_source, dict)
            and runtime_source.get('model') is None
            and runtime_source.get('provider') is not None
            else 'model'
        )
        agent_provider = agent.get('provider')
        if (
            agent.get('model') is None
            and default is None
            and any(
                isinstance(entry := agent.get(key), dict)
                and entry.get('model') is not None
                for key in ('runtime', 'fallback')
            )
        ):
            agent.pop('provider', None)
            selected = None
        else:
            selected = convert(agent, path, default)
        for key in ('runtime', 'fallback'):
            if key in agent and agent[key] is not None:
                entry = _mapping(agent[key], f'{path}.{key}')
                if (
                    entry.get('model') is not None
                    and entry.get('provider') is None
                    and agent_provider is not None
                ):
                    entry['provider'] = agent_provider
                convert(entry, f'{path}.{key}', selected)
        runtime = agent.get('runtime')
        if (
            isinstance(runtime, dict)
            and runtime.get('kind') == 'api'
            and runtime.get('model') is not None
            and runtime['model'] != selected
        ):
            raise InvalidConfigError(
                f'{path}.runtime.{runtime_field}: v0.13 answered with the agent model; this runtime override cannot be preserved',
            )
        subagents = _mapping(agent.get('subagents', {}), f'{path}.subagents')
        definitions = _mapping(
            subagents.get('definitions', {}),
            f'{path}.subagents.definitions',
        )
        parent = selected
        runtime = agent.get('runtime')
        fallback = agent.get('fallback')
        if (
            isinstance(runtime, dict)
            and runtime.get('kind') == 'runner'
            and isinstance(fallback, dict)
        ):
            parent = fallback.get('model') or selected
        for name, value in definitions.items():
            child_path = f'{path}.subagents.definitions.{name}'
            child = _mapping(value, child_path)
            model = child.get('model')
            if model is None:
                child.pop('provider', None)
                continue
            if inherited_execution:
                raise InvalidConfigError(
                    f'{child_path}.model: expand the parent execution preset before upgrading subagents',
                )
            if not isinstance(parent, str):
                raise InvalidConfigError(
                    f'{child_path}.model: no parent API model configured',
                )
            owner = parent.partition('/')[0]
            if child.get('provider') not in (None, owner):
                raise InvalidConfigError(
                    f'{child_path}.provider: subagents must use the parent provider {owner!r}',
                )
            provider = providers.get(owner)
            if (
                isinstance(provider, dict)
                and isinstance(models := provider.get('models'), (list, dict))
                and model not in models
            ):
                raise InvalidConfigError(
                    f'{child_path}.model: parent provider {owner!r} does not list {model!r}',
                )
            child['provider'] = owner
            convert(child, child_path, parent)
    for section in ('agents', 'channels', 'api_keys'):
        for name, value in _section(data, section).items():
            owner = _mapping(value, f'{section}.{name}')
            if 'router' not in owner or owner['router'] is None:
                continue
            path = f'{section}.{name}.router'
            router = _mapping(owner['router'], path)
            decision = router.get('engine') == 'decision'
            convert(router, path, None if decision else default, decision=decision)
            if 'shadow' in router and router['shadow'] is not None:
                convert(
                    _mapping(router['shadow'], f'{path}.shadow'),
                    f'{path}.shadow',
                    decision=True,
                )
    return data


def upgrade_capabilities(document: Document) -> Document:
    data = copy.deepcopy(document)
    for name, value in _section(data, 'providers').items():
        provider = _mapping(value, f'providers.{name}')
        fields = {
            'vision': 'vision',
            'documents': 'documents',
            'cache_control': 'cache',
        }
        if provider.get('type', provider.get('kind')) == 'decision':
            continue
        if not any(field in provider for field in fields) and not isinstance(
            provider.get('models'),
            list,
        ):
            continue
        models = provider.get('models', [])
        overrides = dict[str, Document]()
        if isinstance(models, list) and all(isinstance(model, str) for model in models):
            overrides.update({str(model): {} for model in models})
        elif isinstance(models, dict):
            overrides.update(
                {
                    model: dict(_mapping(flags, f'providers.{name}.models.{model}'))
                    for model, flags in models.items()
                },
            )
        else:
            raise InvalidConfigError(
                f'providers.{name}.models: expected a list or mapping',
            )
        for old, field in fields.items():
            enabled = provider.pop(old, [])
            if not isinstance(enabled, list) or not all(
                isinstance(model, str) for model in enabled
            ):
                raise InvalidConfigError(
                    f'providers.{name}.{old}: expected a list of model names',
                )
            if (
                unknown := {model for model in enabled if isinstance(model, str)}
                - overrides.keys()
            ):
                raise InvalidConfigError(
                    f'providers.{name}.{old}: unknown models {sorted(unknown)!r}',
                )
            for model, flags in overrides.items():
                catalog = model_capabilities(model)
                inferred = getattr(catalog, field, False)
                desired = model in enabled
                flags.pop(field, None)
                if inferred != desired:
                    flags[field] = desired
        provider['models'] = {model: flags for model, flags in overrides.items()}
    return data


def upgrade_permissions(document: Document) -> Document:
    data = copy.deepcopy(document)
    tools = _section(data, 'tools')
    expanded = _v013_expand_presets(copy.deepcopy(data))
    for name, value in _section(expanded, 'agents').items():
        agent = _mapping(value, f'agents.{name}')
        refs = agent.get('tools', [])
        if not isinstance(refs, list):
            raise InvalidConfigError(f'agents.{name}.tools: expected a list')
        for ref in refs:
            ref = _mapping(ref, f'agents.{name}.tools')
            tool = ref.get('name')
            if tool in ('runs', 'schedules'):
                tools.setdefault(str(tool), {'kind': tool})
    for name, value in tools.items():
        tool = _mapping(value, f'tools.{name}')
        if tool.get('kind', name) in ('runs', 'schedules'):
            tool.setdefault('executors', [])
    if tools:
        data['tools'] = tools
    for name, value in _section(data, 'api_keys').items():
        key = _mapping(value, f'api_keys.{name}')
        if isinstance(runs := key.get('runs'), dict):
            runs.setdefault('executors', [])
    return data


def upgrade_tools(document: Document) -> Document:
    data = copy.deepcopy(document)
    tools = _section(data, 'tools')
    for name, value in list(tools.items()):
        tool = _mapping(value, f'tools.{name}')
        if tool == {'kind': name}:
            del tools[name]
    for path, agent in _agents(data):
        if 'tools' in agent:
            values = agent['tools']
            if not isinstance(values, list):
                raise InvalidConfigError(f'{path}.tools: expected a list')
            agent['tools'] = [
                value['name']
                if isinstance(value, dict) and value.keys() == {'name'}
                else value
                for value in values
            ]
    media = list[tuple[str, JsonValue, str]](
        (f'tools.{name}', value, 'vendor')
        for name, value in tools.items()
        if isinstance(value, dict) and value.get('kind') in ('images', 'speech')
    )
    if 'transcription' in data:
        media.append(('transcription', data['transcription'], 'kind'))
    for path, value, vendor_field in media:
        node = _mapping(value, path)
        if not isinstance(model := node.get('model'), str) or 'api_key' not in node:
            continue
        matches = []
        for name, value in _section(data, 'providers').items():
            provider = _mapping(value, f'providers.{name}')
            adapter = provider.get('adapter', provider.get('kind'))
            if provider.get('type', 'llm') != 'llm' or adapter not in (
                'openai',
                'gemini',
            ):
                continue
            base_url = provider.get('base_url')
            if base_url is None:
                base_url = (
                    'https://api.openai.com'
                    if adapter == 'openai'
                    else 'https://generativelanguage.googleapis.com'
                )
            elif isinstance(base_url, str):
                base_url = base_url.rstrip('/').removesuffix(
                    '/v1' if adapter == 'openai' else '/v1beta',
                )
            else:
                continue
            if (
                node.get('api_key') == provider.get('api_key')
                and node.get(vendor_field, 'openai') == adapter
                and node.get(
                    'base_url',
                    'https://api.openai.com'
                    if adapter == 'openai'
                    else 'https://generativelanguage.googleapis.com',
                )
                == base_url
            ):
                matches.append(name)
        if len(matches) == 1:
            node['model'] = f'{matches[0]}/{model}'
            for key in ('api_key', 'base_url', vendor_field):
                node.pop(key, None)
    return data


def upgrade_mcp(document: Document) -> Document:
    data = copy.deepcopy(document)
    consumers = dict[str, list[tuple[str, Document]]]()
    permissions = dict[str, list[Document]]()
    expanded = _v013_expand_presets(copy.deepcopy(data))
    for agent in _section(expanded, 'agents').values():
        refs = _mapping(agent, 'agents').get('mcp', {})
        if isinstance(refs, list):
            for value in refs:
                ref = _mapping(value, 'mcp')
                permissions.setdefault(str(ref.get('server')), []).append(ref)
        elif isinstance(refs, dict):
            for name, value in refs.items():
                permissions.setdefault(name, []).append(
                    {'allow': value}
                    if isinstance(value, list)
                    else _mapping(value, f'mcp.{name}'),
                )

    def collect(server: str, path: str, ref: Document) -> None:
        for field in ('inject', 'bind'):
            _mapping(ref.get(field, {}), f'{path}.{field}')
        consumers.setdefault(server, []).append((path, ref))

    for path, agent in _agents(data):
        refs = agent.get('mcp', {})
        paths = dict[str, str]()
        if isinstance(refs, list):
            converted = dict[str, JsonValue]()
            for index, value in enumerate(refs):
                ref_path = f'{path}.mcp[{index}]'
                ref = _mapping(value, ref_path)
                server = ref.pop('server', None)
                if not isinstance(server, str) or server in converted:
                    raise InvalidConfigError(
                        f'{ref_path}.server: expected a unique server name',
                    )
                converted[server] = ref
                paths[server] = ref_path
            agent['mcp'] = refs = converted
        refs = _mapping(refs, f'{path}.mcp')
        for server, value in refs.items():
            if isinstance(value, list):
                normalized = dict[str, JsonValue](allow=value)
                refs[server] = normalized
                value = normalized
            ref_path = paths.get(server, f'{path}.mcp.{server}')
            collect(server, ref_path, _mapping(value, ref_path))
    sources = [
        (f'assets.sources.{name}', value)
        for name, value in _mapping(
            _section(data, 'assets').get('sources', {}),
            'assets.sources',
        ).items()
    ]
    skills = _section(data, 'skills')
    if 'source' in skills:
        sources.append(('skills.source', skills['source']))
    sources.extend(
        (f'skills.sources.{name}', value)
        for name, value in _mapping(skills.get('sources', {}), 'skills.sources').items()
    )
    for path, value in sources:
        if (
            isinstance(value, dict)
            and isinstance(server := value.get('server'), str)
            and value.get('kind', 'mcp') == 'mcp'
        ):
            collect(server, path, value)
    servers = _section(data, 'mcp_servers')
    for name, refs in consumers.items():
        if name not in servers:
            continue
        server = _mapping(servers[name], f'mcp_servers.{name}')
        for field in ('allow', 'delegate'):
            values = [
                ref.get(field, server.get(field, []))
                for ref in permissions.get(name, [])
            ]
            if values and all(value == values[0] for value in values):
                shared_value = values[0]
                if shared_value:
                    server[field] = copy.deepcopy(shared_value)
                else:
                    server.pop(field, None)
                for _, ref in refs:
                    if ref.get(field) == shared_value:
                        ref.pop(field, None)
        for field in ('inject', 'bind'):
            inherited = _mapping(server.get(field, {}), f'mcp_servers.{name}.{field}')
            effective = [
                inherited | _mapping(ref.get(field, {}), f'{path}.{field}')
                for path, ref in refs
            ]
            shared = {
                key: value
                for key, value in effective[0].items()
                if all(key in values and values[key] == value for values in effective)
            }
            if shared:
                server[field] = inherited | shared
                for _, ref in refs:
                    if isinstance(values := ref.get(field), dict):
                        for key in shared:
                            values.pop(key, None)
                        if not values:
                            ref.pop(field)
    for _, agent in _agents(data):
        refs = _mapping(agent.get('mcp', {}), 'mcp')
        for name, ref in refs.items():
            if isinstance(ref, dict) and ref.keys() == {'allow'}:
                refs[name] = ref['allow']
    return data


def upgrade_assets(document: Document) -> Document:
    data = copy.deepcopy(document)
    defaults = {
        'source': 'default',
        'allow': [],
        'max_concurrency': 1,
        'definitions': {},
        'writable': False,
        'writers': [],
    }
    expanded = _mapping(
        _expand_presets(copy.deepcopy(data)).get('agents', {}),
        'agents',
    )
    presets = _section(data, 'presets')
    expanded_presets = (
        _mapping(
            _expand_presets(
                {
                    **copy.deepcopy(data),
                    'agents': {name: {'extends': name} for name in presets},
                },
            ).get('agents', {}),
            'presets',
        )
        if presets
        else {}
    )
    for path, agent in _agents(data):
        if (
            'extends' in agent
            and 'assets' not in agent
            and any(
                isinstance(setting := agent.get(kind), dict) and 'enabled' in setting
                for kind in ('skills', 'commands', 'subagents', 'brief')
            )
        ):
            section, _, name = path.partition('.')
            effective = _mapping(
                (expanded if section == 'agents' else expanded_presets)[name],
                path,
            )
            inherited_assets = effective.get('assets', [])
            agent['assets'] = [
                kind
                for kind in ('skills', 'commands', 'subagents', 'brief')
                if _mapping(effective.get(kind, {}), f'{path}.{kind}').get(
                    'enabled',
                    kind in inherited_assets
                    if isinstance(inherited_assets, list)
                    else False,
                )
                is True
            ]
        assets = agent.get('assets', [])
        if not isinstance(assets, list):
            raise InvalidConfigError(f'{path}.assets: expected a list')
        for kind in ('skills', 'commands', 'subagents', 'brief'):
            if kind not in agent:
                continue
            setting = _mapping(agent[kind], f'{path}.{kind}')
            if 'enabled' in setting:
                enabled = setting.pop('enabled')
                if not isinstance(enabled, bool):
                    raise InvalidConfigError(
                        f'{path}.{kind}.enabled: expected a boolean',
                    )
                if enabled and kind not in assets:
                    assets.append(kind)
                elif not enabled and kind in assets:
                    raise InvalidConfigError(
                        f'{path}.{kind}.enabled: conflicts with assets',
                    )
            for key, value in list(setting.items()):
                if (
                    'extends' not in agent
                    and key in defaults
                    and value == defaults[key]
                ):
                    del setting[key]
            if not setting:
                del agent[kind]
        if assets:
            agent['assets'] = assets
    return data


def upgrade_sources(document: Document) -> Document:
    """Spell out what a v0.13 MCP source left to built-in Muninn defaults."""
    data = copy.deepcopy(document)
    tools = {'list_tool': 'list_memory_notes', 'read_tool': 'read_memory_note'}
    asset_sources = _section(data, 'assets').get('sources', {})
    for source in _mapping(asset_sources, 'assets.sources').values():
        if not isinstance(source, dict):
            continue
        if source.setdefault('kind', 'mcp') == 'filesystem':
            # v0.13 read these below `root`, so keep reading them.
            source['globs'] = {
                'skill': 'Agents/skills/**/SKILL.md',
                'command': 'Agents/commands/*.md',
                'subagent': 'Agents/agents/*/PROMPT.md',
                **_mapping(source.get('globs', {}), 'assets.sources.globs'),
            }
            source.setdefault('brief_path', 'Agents/AGENTS.md')
        if source['kind'] != 'mcp':
            continue
        for key, value in tools.items():
            source.setdefault(key, value)
        source['globs'] = {
            'skill': 'Agents/@/skills/**/SKILL.md',
            'command': 'Agents/@/commands/*.md',
            'subagent': 'Agents/@/agents/*/PROMPT.md',
            **_mapping(source.get('globs', {}), 'assets.sources.globs'),
        }
        source.setdefault('brief_path', 'Agents/@/AGENTS.md')
    skills = _section(data, 'skills')
    legacy = list(_mapping(skills.get('sources', {}), 'skills.sources').values())
    legacy.append(skills.get('source'))
    for source in legacy:
        if isinstance(source, dict) and source.setdefault('kind', 'mcp') == 'mcp':
            for key, value in tools.items():
                source.setdefault(key, value)
            source.setdefault('glob', 'Agents/@/skills/**/SKILL.md')
    return data


def upgrade_executors(document: Document, *, rename: bool = False) -> Document:
    data = copy.deepcopy(document)
    runners = _section(data, 'runners')
    owners = dict[str, list[str]]()
    locations = list[tuple[str, Document]]()
    for name, value in runners.items():
        runner = _mapping(value, f'runners.{name}')
        values = runner.get('executors', [])
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise InvalidConfigError(
                f'runners.{name}.executors: expected a list of names',
            )
        for executor in values:
            owners.setdefault(str(executor), []).append(name)
        locations.append((f'runners.{name}', runner))
    for path, agent in _agents(data):
        for key in ('runtime', 'fallback'):
            if isinstance(value := agent.get(key), dict):
                if 'executor' in value:
                    if 'executors' in value:
                        raise InvalidConfigError(
                            f'{path}.{key}: executor conflicts with executors',
                        )
                    value['executors'] = [value.pop('executor')]
                locations.append((f'{path}.{key}', value))
    for name, value in _section(data, 'tools').items():
        if isinstance(value, dict) and value.get('kind') in ('runs', 'schedules'):
            locations.append((f'tools.{name}', value))
    for name, value in _section(data, 'api_keys').items():
        if isinstance(value, dict) and isinstance(runs := value.get('runs'), dict):
            locations.append((f'api_keys.{name}.runs', runs))
    invalid = list[str]()
    renamed = dict[str, str]()

    def rename_executor(executor: JsonValue, path: str) -> str:
        if not isinstance(executor, str):
            raise InvalidConfigError(f'{path}: expected an executor name')
        if executor in renamed:
            return renamed[executor]
        valid = (
            len(executor) <= 200
            and re.fullmatch(EXECUTOR_PATTERN, executor) is not None
        )
        replacement = executor
        if not valid:
            if not rename:
                invalid.append(f'{path}={executor!r}')
                return executor
            listed = owners.get(executor, [])
            if len(listed) != 1:
                raise InvalidConfigError(
                    f'{path}: {executor!r} needs exactly one owning runner',
                )
            replacement = f'{listed[0]}/{executor}/default'
        if (
            replacement.partition('/')[0] not in runners
            or len(replacement) > 200
            or re.fullmatch(EXECUTOR_PATTERN, replacement) is None
        ):
            raise InvalidConfigError(
                f'{path}: invalid or unknown runner in {replacement!r}',
            )
        renamed[executor] = replacement
        return replacement

    for path, node in locations:
        if 'executors' not in node:
            continue
        values = node['executors']
        if not isinstance(values, list):
            raise InvalidConfigError(f'{path}.executors: expected a list')
        for index, value in enumerate(values):
            executor = (
                next(iter(value))
                if isinstance(value, dict) and len(value) == 1
                else value
            )
            replacement = rename_executor(executor, f'{path}.executors[{index}]')
            values[index] = (
                {replacement: next(iter(value.values()))}
                if isinstance(value, dict)
                else replacement
            )
    tools = _section(data, 'tools')
    for path, agent in _agents(data):
        references = agent.get('tools', [])
        if not isinstance(references, list):
            raise InvalidConfigError(f'{path}.tools: expected a list')
        for index, value in enumerate(references):
            if not isinstance(value, dict) or not isinstance(
                name := value.get('name'),
                str,
            ):
                continue
            tool = tools.get(name, {})
            kind = tool.get('kind', name) if isinstance(tool, dict) else None
            if kind not in ('runs', 'schedules'):
                continue
            for field in ('params', 'inject'):
                if field not in value:
                    continue
                overlay_path = f'{path}.tools[{index}].{field}'
                overlay = _mapping(value[field], overlay_path)
                if overlay.get('executor') is not None:
                    overlay['executor'] = rename_executor(
                        overlay['executor'],
                        f'{overlay_path}.executor',
                    )
    if invalid:
        raise InvalidConfigError(
            'executors: names require runner/harness/account; use --rename-executors and update runner machines: '
            + ', '.join(invalid),
        )
    for value in runners.values():
        _mapping(value, 'runners').pop('executors', None)
    return data


# These are v0.13 resolve_budget defaults, independent of defaults in future releases.
_V013_BUDGET_DEFAULTS = dict[str, JsonValue](
    max_completion_tokens=None,
    max_iterations=10,
    turn_timeout=300,
    tool_timeout=60,
)


def _effective_budget(agent: Document, defaults: Document, key: str) -> JsonValue:
    value = agent.get(key)
    if value is None and key != 'tool_timeout':
        value = defaults.get(key)
    return _V013_BUDGET_DEFAULTS[key] if value is None else value


_DURATION_ADAPTER = TypeAdapter(DurationSeconds)


def _same_budget(left: JsonValue, right: JsonValue, key: str) -> bool:
    if left == right:
        return True
    if key not in ('turn_timeout', 'tool_timeout'):
        return False
    try:
        return _DURATION_ADAPTER.validate_python(
            left,
        ) == _DURATION_ADAPTER.validate_python(
            right,
        )
    except ValidationError:
        return False


def upgrade_chains(document: Document, *, profiles: bool = True) -> Document:
    data = copy.deepcopy(document)
    default = _section(data, 'defaults').get('model')
    budgets = (
        'max_completion_tokens',
        'max_iterations',
        'turn_timeout',
        'tool_timeout',
    )
    for path, agent in _agents(data):
        if 'use' in agent:
            if any(key in agent for key in ('model', 'runtime', 'fallback')):
                raise InvalidConfigError(
                    f'{path}.use: cannot combine with legacy execution settings',
                )
            continue
        model = agent.pop('model', None) or default
        runtime = _mapping(agent.pop('runtime', {}), f'{path}.runtime')
        kind = runtime.get('kind', 'default')
        if not isinstance(kind, str) or kind not in ('default', 'api', 'runner'):
            raise InvalidConfigError(f'{path}.runtime.kind: cannot convert {kind!r}')
        allowed = {
            'default': {'kind'},
            'api': {'kind', 'model', *budgets},
            'runner': {'kind', 'claim_timeout', 'executors', 'turn_timeout'},
        }[kind]
        if unknown := runtime.keys() - allowed:
            raise InvalidConfigError(f'{path}.runtime.{min(unknown)}: cannot convert')
        # v0.13 passed agent budgets to resolve_budget; runtime budgets never replaced them.
        chain = list[JsonValue]()
        if kind == 'runner':
            executors = runtime.get('executors')
            if not isinstance(executors, list) or not executors:
                raise InvalidConfigError(
                    f'{path}.runtime.executors: expected a non-empty list',
                )
            chain.extend(executors)
            if 'claim_timeout' in runtime:
                agent['claim_timeout'] = runtime['claim_timeout']
            fallback = agent.pop('fallback', None)
            if fallback is not None:
                fallback = _mapping(fallback, f'{path}.fallback')
                if fallback.get('kind') not in ('default', 'api'):
                    raise InvalidConfigError(
                        f'{path}.fallback.kind: only API or default fallbacks can be converted',
                    )
                if unknown := fallback.keys() - {'kind', 'model', *budgets}:
                    raise InvalidConfigError(
                        f'{path}.fallback.{min(unknown)}: cannot convert',
                    )
                fallback_agent = dict(agent)
                if fallback.get('kind') == 'api':
                    fallback_agent.update(
                        {
                            key: fallback[key]
                            for key in budgets
                            if fallback.get(key) is not None
                        },
                    )
                defaults = _section(data, 'defaults')
                for key in budgets:
                    if not _same_budget(
                        _effective_budget(agent, defaults, key),
                        _effective_budget(fallback_agent, defaults, key),
                        key,
                    ):
                        raise InvalidConfigError(
                            f'{path}.fallback.{key}: different entry budgets cannot be represented by one agent budget',
                        )
                selected = fallback.get('model') or model
                if selected is None:
                    raise InvalidConfigError(
                        f'{path}.fallback.model: no model configured',
                    )
                chain.append(selected)
        else:
            if agent.pop('fallback', None) is not None:
                raise InvalidConfigError(
                    f'{path}.fallback: only runner agents can have a fallback',
                )
            selected = runtime.get('model') or model
            if selected is not None:
                chain.append(selected)
        if chain and chain != [default]:
            agent['use'] = chain
    if profiles:
        agents = _section(data, 'agents')
        by_chain = dict[str, list[Document]]()
        for value in agents.values():
            agent = _mapping(value, 'agents')
            if isinstance(chain := agent.get('use'), list):
                by_chain.setdefault(json.dumps(chain, sort_keys=True), []).append(agent)
        shared = _section(data, 'profiles')
        index = 1
        for entries in by_chain.values():
            if len(entries) < 2:
                continue
            while f'p{index}' in shared:
                index += 1
            name = f'p{index}'
            shared[name] = entries[0]['use']
            for agent in entries:
                agent['use'] = name
        if shared:
            data['profiles'] = shared
    return data


def upgrade_routers(document: Document) -> Document:
    data = copy.deepcopy(document)
    for section in ('agents', 'channels', 'api_keys'):
        for name, value in _section(data, section).items():
            owner = _mapping(value, f'{section}.{name}')
            if 'router' not in owner or owner['router'] is None:
                continue
            path = f'{section}.{name}.router'
            router = _mapping(owner['router'], path)
            if 'allowed' in router:
                allowed = router.pop('allowed')
                agents = owner.get('agents', [])
                if (
                    not isinstance(allowed, list)
                    or not isinstance(agents, list)
                    or not all(isinstance(name, str) for name in (*allowed, *agents))
                    or set(allowed) != set(agents)
                ):
                    raise InvalidConfigError(
                        f'{path}.allowed: differs from the owner agents list; conversion would change routing',
                    )
    return data


def upgrade_config(
    document: Document,
    *,
    rename_executors: bool = False,
    profiles: bool = True,
) -> Document:
    leaf_count(document)
    if 'includes' in document:
        raise InvalidConfigError('includes: upgrade a single self-contained file')
    data = _v013_normalize_sections(upgrade_values(document))
    expanded = _section(_v013_expand_presets(copy.deepcopy(data)), 'agents')
    replacement = _section(_expand_presets(copy.deepcopy(data)), 'agents')
    for name, value in _section(data, 'agents').items():
        agent = _mapping(value, f'agents.{name}')
        if 'extends' in agent:
            effective = _mapping(expanded[name], f'agents.{name}')
            for key in ('mcp', 'use', 'tools', 'assets', 'hooks'):
                if key in effective and effective[key] != _mapping(
                    replacement[name],
                    f'agents.{name}',
                ).get(key):
                    agent[key] = copy.deepcopy(effective[key])
    data = upgrade_models(data)
    data = upgrade_capabilities(data)
    data = upgrade_permissions(data)
    data = upgrade_tools(data)
    data = upgrade_mcp(data)
    data = upgrade_assets(data)
    data = upgrade_sources(data)
    data = upgrade_executors(data, rename=rename_executors)
    data = upgrade_chains(data, profiles=profiles)
    data = upgrade_routers(data)
    while True:
        previous = copy.deepcopy(data)
        candidate = upgrade_mcp(data)
        try:
            compare_projections(project_current(data), project_current(candidate))
        except ConfigError:
            candidate = data
        data = candidate
        verify_equivalence(document, data, rename_executors=rename_executors)
        data = consolidate_variables(data)
        verify_equivalence(document, data, rename_executors=rename_executors)
        if data == previous:
            break
    return {'version': 2, **data}


def migration_notes(old: Document) -> tuple[str, ...]:
    return private_channel_notes(_v013_normalize_v2(copy.deepcopy(old)))


def verify_equivalence(
    old: Document,
    new: Document,
    *,
    rename_executors: bool = False,
    registry: SectionRegistry | None = None,
) -> None:
    legacy = _v013_normalize_v2(copy.deepcopy(old))
    compare_projections(
        project_legacy(legacy, rename_executors=rename_executors, registry=registry),
        project_current(new, registry=registry),
    )
