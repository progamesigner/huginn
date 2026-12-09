import copy
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import yaml
from pydantic import JsonValue

from .exceptions import (
    InvalidConfigError,
    InvalidValueReferenceError,
    MissingConfigFileError,
    MissingEnvironmentVariableError,
    MissingSectionError,
    UnknownSectionError,
)
from .registry import HuginnConfig, SectionRegistry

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

    if isinstance(node, str):
        return _interpolate(node, path, environment)

    return node


def _read_yaml(path: Path) -> JsonValue:
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as error:
        raise MissingConfigFileError(
            f'config file {str(path)!r} does not exist',
        ) from error

    return cast(JsonValue, yaml.safe_load(text)) or {}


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


def _merge_keyed_list(
    base_list: list[JsonValue],
    override_list: list[JsonValue],
    key_field: str | None,
) -> list[JsonValue]:
    if key_field is None:
        seen = set[str]()
        result = list[JsonValue]()
        for item in (*base_list, *override_list):
            token = json.dumps(item, sort_keys=True)
            if token not in seen:
                seen.add(token)
                result.append(copy.deepcopy(item))
        return result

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


def _merge_agent_dict(
    base: dict[str, JsonValue],
    override: dict[str, JsonValue],
) -> dict[str, JsonValue]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key == 'extends':
            continue
        if (
            key == 'tools'
            and isinstance(result.get(key), list)
            and isinstance(value, list)
        ):
            result[key] = _merge_keyed_list(
                cast(list[JsonValue], result[key]),
                value,
                'name',
            )
        elif (
            key == 'mcp'
            and isinstance(result.get(key), list)
            and isinstance(value, list)
        ):
            result[key] = _merge_keyed_list(
                cast(list[JsonValue], result[key]),
                value,
                'server',
            )
        elif (
            key == 'hooks'
            and isinstance(result.get(key), list)
            and isinstance(value, list)
        ):
            result[key] = _merge_keyed_list(
                cast(list[JsonValue], result[key]),
                value,
                None,
            )
        elif isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _merge_agent_dict(
                cast(dict[str, JsonValue], result[key]),
                value,
            )
        else:
            result[key] = copy.deepcopy(value)
    return result


def _expand_presets(resolved: dict[str, JsonValue]) -> dict[str, JsonValue]:
    presets_raw = resolved.pop('presets', None)
    presets = dict[str, dict[str, JsonValue]]()
    if presets_raw is not None:
        if not isinstance(presets_raw, dict):
            raise InvalidConfigError('presets must be a mapping of preset names')
        for name, body in presets_raw.items():
            if not isinstance(body, dict):
                raise InvalidConfigError(f'presets.{name} must be a mapping')
            presets[name] = body

    def resolve_preset(name: str, stack: tuple[str, ...] = ()) -> dict[str, JsonValue]:
        if name in stack:
            raise InvalidConfigError(
                f'presets cycle detected: {" -> ".join((*stack, name))}',
            )
        if name not in presets:
            raise InvalidConfigError(f'unknown preset {name!r}')
        body = presets[name]
        return apply_extends(body, (*stack, name))

    def apply_extends(
        body: dict[str, JsonValue],
        stack: tuple[str, ...] = (),
    ) -> dict[str, JsonValue]:
        extends = body.get('extends')
        if extends is None:
            return _normalize_agent_shorthands(body)
        if isinstance(extends, str):
            names = [extends]
        elif isinstance(extends, list) and all(isinstance(x, str) for x in extends):
            names = [x for x in extends if isinstance(x, str)]
        else:
            raise InvalidConfigError('extends must be a preset name or list of names')
        acc = dict[str, JsonValue]()
        for preset_name in names:
            acc = _merge_agent_dict(acc, resolve_preset(preset_name, stack))
        merged = _merge_agent_dict(acc, body)
        return _normalize_agent_shorthands(merged)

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
    if isinstance(caps := data.pop('capabilities', None), dict):
        for field in ('vision', 'documents', 'cache_control'):
            if field in caps and field not in data:
                data[field] = caps[field]
    return data


def _normalize_runtime(runtime: JsonValue) -> JsonValue:
    if not isinstance(runtime, dict):
        return runtime
    data = copy.deepcopy(runtime)
    if 'executor' in data and 'executors' not in data:
        data['executors'] = [data.pop('executor')]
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
    if 'runtime' in out:
        out['runtime'] = _normalize_runtime(out['runtime'])
    if 'fallback' in out:
        out['fallback'] = _normalize_runtime(out['fallback'])
    return out


def _normalize_v2(resolved: dict[str, JsonValue]) -> dict[str, JsonValue]:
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
            name: _normalize_provider(entry) for name, entry in providers.items()
        }

    return _expand_presets(data)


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
        sections[spec.key] = spec.resolved.model_validate_json(json.dumps(node))

    return HuginnConfig(sections)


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
    config = _parse_sections(normalized, registry)

    for spec in registry:
        if spec.validate is not None:
            spec.validate(config)

    return config
