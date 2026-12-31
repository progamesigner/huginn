import copy
import json
import math
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import yaml
from pydantic import JsonValue, ValidationError

_YAML_LOADER = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)

from app.contracts.runs import EXECUTOR_PATTERN

from .exceptions import (
    InvalidConfigError,
    InvalidValueReferenceError,
    MissingConfigFileError,
    MissingEnvironmentVariableError,
    MissingSectionError,
    UnknownSectionError,
)
from .llm import parse_model_ref
from .registry import HuginnConfig, SectionRegistry

REMOVED_KEYS = {
    'model': 'removed from agents; use use: [provider/model]',
    'runtime': 'removed; use use: [runner/harness/account]',
    'fallback': 'removed from agents; put fallbacks in use',
    'allowed': 'removed; router candidates come from the channel or API key agents list',
    'executors': 'removed; executor names start with the runner name, e.g. {kind}/codex/main',
    'server': 'removed; use an MCP mapping key: mcp: {{{value}: {{allow: [...]}}}}',
    'enabled': 'removed; list {kind} in {agent}.assets',
    'mcp': 'list form removed; write mcp: {{memory: [recall_memory_notes]}} or mcp: {{memory: {{allow: [...]}}}}',
    'provider': 'removed; write model: {value}/{model}',
    'vision': 'removed; capabilities follow the model (override under models)',
    'documents': 'removed; capabilities follow the model (override under models)',
    'cache_control': 'removed; capabilities follow the model (override under models)',
}

_ENV_PATTERN = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
type Environment = Mapping[str, str]


def _interpolate(
    text: str,
    path: str,
    environment: Environment,
) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in environment:
            raise MissingEnvironmentVariableError(
                f'{path}: environment variable {name!r} is not set',
            )

        return environment[name]

    return _ENV_PATTERN.sub(replace, text)


def _resolve_value_from(
    reference: JsonValue,
    path: str,
    environment: Environment,
) -> JsonValue:
    match reference:
        case {'env': str(name), **rest} if not rest:
            if name not in environment:
                raise MissingEnvironmentVariableError(
                    f'{path}: environment variable {name!r} is not set',
                )

            return environment[name]
        case {'file': str(file_path), **rest} if not rest:
            try:
                return Path(file_path).read_text(encoding='utf-8').strip()
            except OSError as error:
                raise MissingConfigFileError(
                    f'{path}: file {file_path!r} does not exist',
                ) from error
        case _:
            raise InvalidValueReferenceError(
                f'{path}: value_from must be exactly one of {{env: NAME}} or {{file: PATH}}',
            )


def _resolve_references(
    node: JsonValue,
    environment: Environment,
    path: str = '',
) -> JsonValue:
    if isinstance(node, dict):
        if node.keys() == {'value_from'}:
            return _resolve_value_from(node['value_from'], path, environment)

        return {
            key: _resolve_references(
                value,
                environment,
                f'{path}.{key}' if path else f'{key}',
            )
            for key, value in node.items()
        }

    if isinstance(node, list):
        return [
            _resolve_references(item, environment, f'{path}[{index}]')
            for index, item in enumerate(node)
        ]

    if isinstance(node, float) and not math.isfinite(node):
        raise InvalidConfigError(f'{path}: non-finite numbers are not JSON values')

    if isinstance(node, str):
        return _interpolate(node, path, environment)

    return node


def _safe_load_yaml(text: str) -> object:
    try:
        loader = _YAML_LOADER(text)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError:
        return yaml.safe_load(text)


def _read_yaml(path: Path) -> JsonValue:
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as error:
        raise MissingConfigFileError(
            f'config file {str(path)!r} does not exist',
        ) from error

    return cast(JsonValue, _safe_load_yaml(text)) or {}


def _merge_documents(
    base: dict[str, JsonValue],
    incoming: dict[str, JsonValue],
    source: str,
) -> None:
    for key, value in incoming.items():
        if key not in base:
            base[key] = value
            continue
        existing = base[key]
        if isinstance(existing, dict) and isinstance(value, dict):
            for subkey, subval in value.items():
                if subkey in existing:
                    raise InvalidConfigError(
                        f'{key}.{subkey}: duplicate entry from include {source!r}',
                    )
                existing[subkey] = subval
        else:
            raise InvalidConfigError(
                f'{key}: duplicate section from include {source!r}',
            )


def _load_with_includes(
    path: Path,
    stack: tuple[Path, ...] = (),
) -> dict[str, JsonValue]:
    resolved_path = path.resolve()
    if resolved_path in stack:
        chain = ' -> '.join(str(p) for p in (*stack, resolved_path))
        raise InvalidConfigError(f'includes cycle detected: {chain}')

    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise InvalidConfigError('config root must be a mapping of sections')

    if not stack:
        version = raw.get('version')
        if version not in (1, 2):
            found = repr(version) if 'version' in raw else '(none)'
            raise InvalidConfigError(
                f'unsupported config version {found}; expected 1 or 2',
            )

    includes = raw.get('includes')
    merged = dict[str, JsonValue]()
    if includes is not None:
        if not isinstance(includes, list) or not all(
            isinstance(item, str) for item in includes
        ):
            raise InvalidConfigError('includes must be a list of file paths or globs')
        parent = path.parent
        for item in includes:
            if not isinstance(item, str):
                raise InvalidConfigError(
                    'includes must be a list of file paths or globs',
                )
            pattern = item
            if any(char in pattern for char in '*?['):
                matches = sorted(parent.glob(pattern))
                for match_path in matches:
                    if match_path.is_file():
                        child = _load_with_includes(
                            match_path,
                            (*stack, resolved_path),
                        )
                        _merge_documents(merged, child, str(match_path))
            else:
                target = (
                    (parent / pattern)
                    if not Path(pattern).is_absolute()
                    else Path(pattern)
                )
                child = _load_with_includes(target, (*stack, resolved_path))
                _merge_documents(merged, child, pattern)

    own = {k: v for k, v in raw.items() if k != 'includes'}
    _merge_documents(merged, own, str(path))
    return merged


def _merge_hooks(
    base_list: list[JsonValue],
    override_list: list[JsonValue],
) -> list[JsonValue]:
    seen = set[str]()
    result = list[JsonValue]()
    for item in (*base_list, *override_list):
        token = json.dumps(item, sort_keys=True)
        if token not in seen:
            seen.add(token)
            result.append(copy.deepcopy(item))
    return result


def _merge_agent_dict(
    base: dict[str, JsonValue],
    override: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key == 'extends':
            continue
        if key == 'vars' and isinstance(value, dict):
            previous = result.get(key, {})
            result[key] = (previous if isinstance(previous, dict) else {}) | value
        elif key in ('mcp', 'use', 'tools', 'assets'):
            result[key] = copy.deepcopy(value)
        elif (
            key == 'hooks'
            and isinstance(result.get(key), list)
            and isinstance(value, list)
        ):
            result[key] = _merge_hooks(
                cast(list[JsonValue], result[key]),
                value,
            )
        elif isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _merge_agent_dict(
                cast(dict[str, JsonValue], result[key]),
                value,
            )
        else:
            result[key] = copy.deepcopy(value)
    return result


def _expand_presets(
    resolved: dict[str, JsonValue],
    *,
    merge: Callable[
        [dict[str, JsonValue], dict[str, JsonValue]],
        dict[str, JsonValue],
    ] = _merge_agent_dict,
    shorthands: Callable[[dict[str, JsonValue]], dict[str, JsonValue]] | None = None,
    validate_vars: bool = True,
) -> dict[str, JsonValue]:
    normalize_body = shorthands or _normalize_agent_shorthands
    presets_raw = resolved.pop('presets', None)
    presets = dict[str, dict[str, JsonValue]]()
    if presets_raw is not None:
        if not isinstance(presets_raw, dict):
            raise InvalidConfigError('presets must be a mapping of preset names')
        for name, body in presets_raw.items():
            if not isinstance(body, dict):
                raise InvalidConfigError(f'presets.{name} must be a mapping')
            if validate_vars and 'vars' in body:
                variables = body['vars']
                if not isinstance(variables, dict) or any(
                    isinstance(value, (dict, list)) for value in variables.values()
                ):
                    raise InvalidConfigError(
                        f'presets.{name}.vars: expected scalar values',
                    )
            presets[name] = body

    preset_cache = dict[str, dict[str, JsonValue]]()

    def resolve_preset(name: str, stack: tuple[str, ...] = ()) -> dict[str, JsonValue]:
        if name in stack:
            raise InvalidConfigError(
                f'presets cycle detected: {" -> ".join((*stack, name))}',
            )
        if name not in presets:
            raise InvalidConfigError(f'unknown preset {name!r}')
        cached = preset_cache.get(name)
        if cached is not None:
            return cached
        resolved_preset = apply_extends(presets[name], (*stack, name))
        preset_cache[name] = resolved_preset
        return resolved_preset

    def apply_extends(
        body: dict[str, JsonValue],
        stack: tuple[str, ...] = (),
    ) -> dict[str, JsonValue]:
        extends = body.get('extends')
        if extends is None:
            return normalize_body(body)
        if isinstance(extends, str):
            names = [extends]
        elif isinstance(extends, list) and all(isinstance(x, str) for x in extends):
            names = [x for x in extends if isinstance(x, str)]
        else:
            raise InvalidConfigError('extends must be a preset name or list of names')
        acc = dict[str, JsonValue]()
        for preset_name in names:
            acc = merge(acc, resolve_preset(preset_name, stack))
        merged = merge(acc, body)
        return normalize_body(merged)

    agents = resolved.get('agents')
    if isinstance(agents, dict):
        expanded = dict[str, JsonValue]()
        for agent_name, agent_body in agents.items():
            if isinstance(agent_body, dict):
                expanded[agent_name] = apply_extends(agent_body)
            else:
                expanded[agent_name] = agent_body
        resolved['agents'] = expanded
    return resolved


def _normalize_provider(entry: JsonValue) -> JsonValue:
    if not isinstance(entry, dict):
        return entry
    data = copy.deepcopy(entry)
    kind = data.pop('kind', None)
    if kind == 'decision':
        data.setdefault('type', 'decision')
    elif isinstance(kind, str) and 'adapter' not in data:
        data['adapter'] = kind
    if 'protocol' in data and 'adapter' not in data:
        data['adapter'] = data.pop('protocol')
    if data.get('type') == 'decision' and 'base_url' in data and 'url' not in data:
        data['url'] = data.pop('base_url')
    return data


def _normalize_tool_ref(item: JsonValue) -> JsonValue:
    if isinstance(item, str):
        return {'name': item}
    if isinstance(item, dict) and 'defaults' in item and 'params' not in item:
        data = copy.deepcopy(item)
        data['params'] = data.pop('defaults')
        return data
    return item


def _normalize_agent_shorthands(body: dict[str, JsonValue]) -> dict[str, JsonValue]:
    out = copy.deepcopy(body)
    out.pop('extends', None)
    if (
        isinstance(inst := out.get('instructions'), dict)
        and set(inst.keys()) == {'file'}
        and isinstance(inst['file'], str)
    ):
        out.pop('instructions')
        out['instructions_file'] = inst['file']
    if isinstance(tools := out.get('tools'), list):
        out['tools'] = [_normalize_tool_ref(item) for item in tools]
    return out


def _normalize_v2(resolved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    data = dict(resolved)
    data.pop('version', None)

    if 'mcp' in data:
        if 'mcp_servers' in data:
            raise InvalidConfigError('cannot specify both mcp and mcp_servers')
        data['mcp_servers'] = data.pop('mcp')

    if isinstance(providers := data.get('providers'), dict):
        data['providers'] = {
            name: _normalize_provider(entry) for name, entry in providers.items()
        }

    expanded = _expand_presets(data)
    if isinstance(agents := expanded.get('agents'), dict):
        for name, agent in agents.items():
            if isinstance(agent, dict) and isinstance(agent.get('mcp'), list):
                hint = REMOVED_KEYS['mcp'].format()
                raise InvalidConfigError(f'agents.{name}.mcp: {hint}')
    return expanded


def _resolve_media_provider(
    node: JsonValue,
    providers: dict[str, JsonValue],
    path: str,
    vendor_field: str,
) -> None:
    if not isinstance(node, dict):
        return
    model = node.get('model')
    if not isinstance(model, str) or '/' not in model:
        return
    ref = parse_model_ref(model, f'{path}.model')
    for field in ('api_key', 'base_url', vendor_field):
        if field in node:
            raise InvalidConfigError(
                f'{path}.{field}: cannot combine with a provider/model model',
            )
    provider = providers.get(ref.provider)
    if not isinstance(provider, dict) or provider.get('type', 'llm') != 'llm':
        raise InvalidConfigError(
            f'{path}.model: unknown llm provider {ref.provider!r}',
        )
    adapter = provider.get('adapter')
    if adapter not in ('openai', 'gemini'):
        raise InvalidConfigError(
            f'{path}.model: provider {ref.provider!r} adapter {adapter!r} '
            'does not support media; expected openai or gemini',
        )
    node['model'] = ref.model
    node[vendor_field] = adapter
    if 'api_key' in provider:
        node['api_key'] = provider['api_key']
    if isinstance(base_url := provider.get('base_url'), str):
        suffix = '/v1' if adapter == 'openai' else '/v1beta'
        node['base_url'] = base_url.rstrip('/').removesuffix(suffix)


def _normalize_media(resolved: dict[str, JsonValue]) -> None:
    providers = resolved.get('providers')
    if not isinstance(providers, dict):
        providers = {}
    tools = resolved.get('tools')
    if isinstance(tools, dict):
        for name, node in tools.items():
            if isinstance(node, dict) and node.get('kind') in ('images', 'speech'):
                _resolve_media_provider(node, providers, f'tools.{name}', 'vendor')
    _resolve_media_provider(
        resolved.get('transcription'),
        providers,
        'transcription',
        'kind',
    )


def _normalize_executors(resolved: dict[str, JsonValue]) -> None:
    runners = resolved.get('runners')
    names = set(runners) if isinstance(runners, dict) else set()

    def normalize(node: JsonValue, path: str) -> None:
        if not isinstance(node, dict) or not isinstance(
            values := node.get('executors'),
            list,
        ):
            return
        for index, value in enumerate(values):
            if isinstance(value, dict) and len(value) == 1 and 'executor' not in value:
                executor, model = next(iter(value.items()))
                value = {'executor': executor, 'model': model}
                values[index] = value
            if node.get('kind') == 'runs' and value == 'huginn':
                continue
            executor = value.get('executor') if isinstance(value, dict) else value
            field = f'{path}.executors[{index}]'
            if isinstance(executor, str):
                if (
                    len(executor) > 200
                    or re.fullmatch(EXECUTOR_PATTERN, executor) is None
                ):
                    raise InvalidConfigError(
                        f'{field}: expected runner/harness/account with non-empty segments',
                    )
                if executor.partition('/')[0] not in names:
                    raise InvalidConfigError(
                        f'{field}: unknown runner {executor.partition("/")[0]!r}',
                    )

    if isinstance(tools := resolved.get('tools'), dict):
        for name, tool in tools.items():
            if isinstance(tool, dict) and tool.get('kind') in ('runs', 'schedules'):
                normalize(tool, f'tools.{name}')
    if isinstance(keys := resolved.get('api_keys'), dict):
        for name, key in keys.items():
            if isinstance(key, dict):
                normalize(key.get('runs'), f'api_keys.{name}.runs')


def _normalize_use(resolved: dict[str, JsonValue]) -> None:
    providers = resolved.get('providers')
    provider_names = (
        {
            name
            for name, value in providers.items()
            if isinstance(value, dict) and value.get('type', 'llm') == 'llm'
        }
        if isinstance(providers, dict)
        else set()
    )
    runners = resolved.get('runners')
    runner_names = set(runners) if isinstance(runners, dict) else set()
    all_providers = set(providers) if isinstance(providers, dict) else set()
    if overlap := sorted(all_providers & runner_names):
        name = overlap[0]
        raise InvalidConfigError(
            f'providers.{name} and runners.{name}: names must be distinct',
        )

    def chain(values: JsonValue, path: str) -> list[JsonValue]:
        if not isinstance(values, list) or not values:
            raise InvalidConfigError(f'{path}: expected a non-empty list')
        entries = list[JsonValue]()
        for index, entry in enumerate(values):
            field = f'{path}[{index}]'
            model = None
            mapping = isinstance(entry, dict)
            if mapping:
                if len(entry) != 1:
                    raise InvalidConfigError(
                        f'{field}: expected a single executor/model mapping',
                    )
                entry, model = next(iter(entry.items()))
                if model is not None and (not isinstance(model, str) or not model):
                    raise InvalidConfigError(
                        f'{field}: model must be a non-empty string or null',
                    )
            if not isinstance(entry, str):
                raise InvalidConfigError(f'{field}: expected an API model or executor')
            owner = entry.partition('/')[0]
            if owner in provider_names:
                if mapping:
                    raise InvalidConfigError(
                        f'{field}: model overrides require an executor',
                    )
                parse_model_ref(entry, field)
                entries.append(entry)
            elif owner in runner_names:
                if len(entry) > 200 or re.fullmatch(EXECUTOR_PATTERN, entry) is None:
                    raise InvalidConfigError(
                        f'{field}: expected runner/harness/account with non-empty segments',
                    )
                entries.append({'executor': entry, 'model': model})
            else:
                raise InvalidConfigError(
                    f'{field}: unknown provider or runner {owner!r}',
                )
        return entries

    profiles = resolved.get('profiles', {})
    if not isinstance(profiles, dict):
        raise InvalidConfigError('profiles: expected a mapping')
    normalized = {
        name: chain(values, f'profiles.{name}') for name, values in profiles.items()
    }
    if 'profiles' in resolved:
        resolved['profiles'] = {name: values for name, values in normalized.items()}
    defaults = resolved.get('defaults')
    default_model = defaults.get('model') if isinstance(defaults, dict) else None
    if isinstance(agents := resolved.get('agents'), dict):
        for name, agent in agents.items():
            if not isinstance(agent, dict):
                continue
            path = f'agents.{name}.use'
            for key in ('model', 'runtime', 'fallback'):
                if key in agent:
                    raise InvalidConfigError(
                        f'agents.{name}.{key}: {REMOVED_KEYS[key]}',
                    )
            values = agent.get(
                'use',
                [default_model] if default_model is not None else None,
            )
            if isinstance(values, str):
                if values not in normalized:
                    raise InvalidConfigError(f'{path}: unknown profile {values!r}')
                agent['use'] = copy.deepcopy(normalized[values])
            else:
                agent['use'] = chain(values, path)


def _parse_sections(
    resolved: dict[str, JsonValue],
    registry: SectionRegistry,
) -> HuginnConfig:
    if unknown := sorted(key for key in resolved if key not in registry):
        known = ', '.join(sorted(spec.key for spec in registry)) or 'none'
        raise UnknownSectionError(
            f'unknown config sections: {", ".join(unknown)}; known: {known}',
        )

    sections = {}
    for spec in registry:
        node = resolved.get(spec.key)
        if node is None:
            if spec.required:
                raise MissingSectionError(f'{spec.key}: section is required')

            node = {}

        # NOTE: Use JSON-mode so strict mode accepts YAML's plain lists as tuples
        try:
            sections[spec.key] = spec.resolved.model_validate_json(json.dumps(node))
        except ValidationError as error:
            for detail in error.errors():
                if detail['type'] != 'extra_forbidden':
                    continue
                key = str(detail['loc'][-1])
                if key in REMOVED_KEYS:
                    location = detail['loc']
                    parent = node
                    path = spec.key
                    for part in location[:-1]:
                        if isinstance(parent, dict) and str(part) in parent:
                            path += f'.{part}'
                            parent = parent[str(part)]
                        elif isinstance(parent, list) and isinstance(part, int):
                            path += f'[{part}]'
                            parent = parent[part]
                    model = (
                        parent.get('model', 'MODEL')
                        if isinstance(parent, dict)
                        else 'MODEL'
                    )
                    hint = REMOVED_KEYS[key].format(
                        value=detail['input'],
                        model=model,
                        kind=path.rsplit('.', 1)[-1],
                        agent=path.rsplit('.', 1)[0],
                    )
                    raise InvalidConfigError(
                        f'{path}.{key}: {hint}',
                    ) from error
            raise

    return HuginnConfig(sections)


def _validate_vars(data: dict[str, JsonValue]) -> None:
    def mapping(value: JsonValue) -> dict[str, JsonValue]:
        return value if isinstance(value, dict) else {}

    servers = mapping(data.get('mcp_servers'))
    hooks = mapping(data.get('hooks'))
    sources = mapping(mapping(data.get('assets')).get('sources'))
    legacy = mapping(data.get('skills'))
    skill_sources = mapping(legacy.get('sources'))
    if isinstance(source := legacy.get('source'), dict):
        skill_sources = {**skill_sources, 'default': source}
    for name, raw in mapping(data.get('agents')).items():
        agent = mapping(raw)
        variables = mapping(agent.get('vars'))

        def check(
            node: JsonValue,
            path: str,
            *,
            defaults: bool = False,
            variables: dict[str, JsonValue] = variables,
            agent_name: str = name,
        ) -> None:
            local = mapping(node)
            bindings = mapping(local.get('bind'))
            origins = {key: path for key in bindings}
            if defaults:
                server = str(local.get('server'))
                inherited = mapping(mapping(servers.get(server)).get('bind'))
                origins = {
                    **{key: f'mcp_servers.{server}' for key in inherited},
                    **origins,
                }
                bindings = inherited | bindings
            for key, value in bindings.items():
                if isinstance(value, str) and value.startswith('vars.'):
                    var = value.removeprefix('vars.')
                    if var not in variables:
                        raise InvalidConfigError(
                            f'agents.{agent_name}: {origins[key]}.bind.{key}: '
                            f'undefined var {var!r}',
                        )

        for server, ref in mapping(agent.get('mcp')).items():
            check(
                {**mapping(ref), 'server': server},
                f'agents.{name}.mcp.{server}',
                defaults=True,
            )
        if isinstance(refs := agent.get('tools'), list):
            for index, ref in enumerate(refs):
                check(ref, f'agents.{name}.tools[{index}]')
        if isinstance(names := agent.get('hooks'), list):
            for hook in names:
                check(hooks.get(str(hook)), f'hooks.{hook}')
        for kind in ('skills', 'commands', 'subagents', 'brief'):
            setting = mapping(agent.get(kind))
            if kind not in cast(
                list[JsonValue],
                agent.get('assets', []),
            ) and not setting.get('source'):
                continue
            source_name = str(setting.get('source') or 'default')
            if source_name in sources:
                check(
                    sources[source_name],
                    f'assets.sources.{source_name}',
                    defaults=True,
                )
            elif kind == 'skills' and source_name in skill_sources:
                check(skill_sources[source_name], f'skills.sources.{source_name}')


def load_config(
    path: str | Path,
    registry: SectionRegistry,
    environment: Environment = os.environ,
) -> HuginnConfig:
    raw = _load_with_includes(Path(path))
    resolved = _resolve_references(raw, environment=environment)
    if not isinstance(resolved, dict):
        raise InvalidConfigError('config root must be a mapping of sections')

    normalized = _normalize_v2(resolved)
    _normalize_use(normalized)
    _normalize_media(normalized)
    _normalize_executors(normalized)
    config = _parse_sections(normalized, registry)
    _validate_vars(normalized)

    for spec in registry:
        if spec.validate is not None:
            spec.validate(config)

    return config
