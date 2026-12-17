import copy
import json
import re
from collections.abc import Iterator
from typing import cast

from pydantic import JsonValue

from .equivalence import same_value as _same
from .exceptions import ConfigError
from .loader import _expand_presets
from .upgrade_oracle import compare_projections, project_current

type Document = dict[str, JsonValue]


def _mapping(value: JsonValue) -> Document:
    return value if isinstance(value, dict) else {}


def _owners(data: Document) -> Iterator[Document]:
    for section in ('presets', 'agents'):
        for node in _mapping(data.get(section)).values():
            if isinstance(node, dict):
                yield node


def _references(node: Document, section: str, name: str) -> bool:
    if section == 'hooks':
        return isinstance(refs := node.get('hooks'), list) and name in refs
    return any(
        _mapping(node.get(kind)).get('source') == name
        or (
            name == 'default'
            and kind in cast(list[JsonValue], node.get('assets', []))
            and not _mapping(node.get(kind)).get('source')
        )
        for kind in ('skills', 'commands', 'subagents', 'brief')
    )


def _definitions(data: Document, section: str) -> Document:
    return (
        _mapping(data.get('hooks'))
        if section == 'hooks'
        else _mapping(_mapping(data.get('assets')).get('sources'))
    )


def _consolidate(data: Document, section: str, names: list[str]) -> Document:
    candidate = copy.deepcopy(data)
    definitions = _definitions(candidate, section)
    field = 'arguments' if section == 'hooks' else 'inject'
    shared_name = names[0]
    if section == 'assets' and shared_name != 'default':
        shared_name = 'shared'
        suffix = 1
        while shared_name in definitions and shared_name not in names:
            suffix += 1
            shared_name = f'shared_{suffix}'
    values = {name: _mapping(_mapping(definitions[name]).get(field)) for name in names}
    differing = [
        key
        for key in values[names[0]]
        if any(not _same(values[name][key], values[names[0]][key]) for name in names)
    ]
    if not differing:
        return data
    owners = list(_owners(candidate))
    if any(
        not any(_references(node, section, name) for node in owners) for name in names
    ):
        return data
    variables = dict[str, str]()
    for key in differing:
        stem = re.sub(r'[^A-Za-z0-9_-]', '_', key).strip('_-') or 'value'
        variable = stem
        suffix = 1
        while variable in variables.values() or any(
            variable in _mapping(node.get('vars'))
            and not _same(_mapping(node.get('vars'))[variable], values[name][key])
            for node in owners
            for name in names
            if _references(node, section, name)
        ):
            suffix += 1
            variable = f'{stem}_{suffix}'
        variables[key] = variable
    for node in owners:
        referenced = [name for name in names if _references(node, section, name)]
        if not referenced:
            continue
        if section == 'hooks' and len(referenced) > 1:
            return data
        if any(not _same(values[name], values[referenced[0]]) for name in referenced):
            return data
        node['vars'] = {
            **_mapping(node.get('vars')),
            **{
                variable: values[referenced[0]][key]
                for key, variable in variables.items()
            },
        }
        if section == 'hooks':
            refs = node['hooks']
            if isinstance(refs, list):
                node['hooks'] = [names[0] if name in names else name for name in refs]
        else:
            for kind in ('skills', 'commands', 'subagents', 'brief'):
                setting = _mapping(node.get(kind))
                if setting.get('source') in names:
                    setting['source'] = shared_name
    shared = _mapping(definitions[names[0]])
    fixed = _mapping(shared.get(field))
    bindings = _mapping(shared.get('bind'))
    for key, variable in variables.items():
        fixed.pop(key)
        bindings[key] = f'vars.{variable}'
    shared['bind'] = bindings
    if not fixed:
        shared.pop(field, None)
    if section == 'assets':
        definitions[shared_name] = shared
    for name in names:
        if name != shared_name:
            definitions.pop(name)
    try:
        compare_projections(project_current(data), project_current(candidate))
    except ConfigError:
        return data
    return candidate


def _consolidate_definitions(document: Document) -> Document:
    data = copy.deepcopy(document)
    for section in ('hooks', 'assets'):
        groups = dict[str, list[str]]()
        field = 'arguments' if section == 'hooks' else 'inject'
        for name, raw in _definitions(data, section).items():
            definition = _mapping(raw)
            if definition.get('kind', 'mcp') != 'mcp':
                continue
            template = copy.deepcopy(definition)
            template[field] = {
                key: ['scalar']
                if not isinstance(value, (dict, list))
                else ['fixed', value]
                for key, value in _mapping(definition.get(field)).items()
            }
            groups.setdefault(json.dumps(template, sort_keys=True), []).append(name)
        for names in groups.values():
            owners = list(_owners(data))
            names = [
                name
                for name in names
                if any(_references(node, section, name) for node in owners)
            ]
            if section == 'assets' and 'default' in names:
                names = ['default', *(name for name in names if name != 'default')]
            if len(names) >= 2:
                data = _consolidate(data, section, names)
    return data


def _hoist_variables(data: Document) -> Document:
    candidate = copy.deepcopy(data)
    for node in _owners(candidate):
        variables = _mapping(node.get('vars'))
        for raw in _mapping(node.get('mcp')).values():
            ref = _mapping(raw)
            inject = _mapping(ref.get('inject'))
            for key, value in list(inject.items()):
                matches = [
                    name
                    for name, variable in variables.items()
                    if _same(variable, value)
                ]
                variable = (
                    key if key in matches else matches[0] if len(matches) == 1 else None
                )
                if variable is not None:
                    ref['bind'] = {**_mapping(ref.get('bind')), key: f'vars.{variable}'}
                    inject.pop(key)
            if not inject:
                ref.pop('inject', None)
    for server_name, raw in _mapping(candidate.get('mcp_servers')).items():
        server = _mapping(raw)
        consumers = [
            _mapping(ref)
            for node in _owners(candidate)
            for name, ref in _mapping(node.get('mcp')).items()
            if name == server_name
        ]
        consumers.extend(
            _mapping(source)
            for source in _definitions(candidate, 'assets').values()
            if _mapping(source).get('server') == server_name
        )
        if not consumers:
            continue
        shared = {
            key: value
            for key, value in _mapping(consumers[0].get('bind')).items()
            if isinstance(value, str)
            and value.startswith('vars.')
            and all(_mapping(ref.get('bind')).get(key) == value for ref in consumers)
        }
        if not shared:
            continue
        server['bind'] = {**_mapping(server.get('bind')), **shared}
        for key in shared:
            _mapping(server.get('inject')).pop(key, None)
            for ref in consumers:
                _mapping(ref.get('bind')).pop(key, None)
                if not ref.get('bind'):
                    ref.pop('bind', None)
        if not server.get('inject'):
            server.pop('inject', None)
    try:
        compare_projections(project_current(data), project_current(candidate))
    except ConfigError:
        return data
    return candidate


def _leaf_count(value: JsonValue) -> int:
    if isinstance(value, dict):
        return sum(_leaf_count(item) for item in value.values()) or 1
    if isinstance(value, list):
        return sum(_leaf_count(item) for item in value) or 1
    return 1


def _override(
    key: str,
    inherited: JsonValue,
    previous: JsonValue,
    *,
    missing: bool,
) -> JsonValue:
    if missing:
        previous = (
            {}
            if isinstance(inherited, dict)
            else []
            if isinstance(inherited, list)
            else None
        )
    if (
        isinstance(inherited, dict)
        and isinstance(previous, dict)
        and key not in ('mcp', 'use', 'tools', 'assets')
    ):
        return {
            **copy.deepcopy(previous),
            **{
                name: _override(
                    name,
                    value,
                    previous.get(name),
                    missing=name not in previous,
                )
                for name, value in inherited.items()
            },
        }
    return copy.deepcopy(previous)


def hoist_presets(document: Document, *, majority: bool = False) -> Document:
    data = copy.deepcopy(document)
    baseline = project_current(data)
    current_leaves = _leaf_count(data) if majority else 0
    for name in _mapping(data.get('presets')):
        parent = _mapping(_mapping(data.get('presets'))[name])
        owners = list(_owners(data))
        children = [
            node
            for node in owners
            if node.get('extends') == name
            or (
                isinstance(node.get('extends'), list)
                and name in cast(list[JsonValue], node['extends'])
            )
        ]
        if not children:
            continue
        expanded = _mapping(
            _expand_presets(
                {
                    'presets': copy.deepcopy(data.get('presets', {})),
                    'agents': {
                        str(index): copy.deepcopy(node)
                        for index, node in enumerate(owners)
                    },
                },
            ).get('agents'),
        )
        effective = {
            id(node): _mapping(expanded[str(index)])
            for index, node in enumerate(owners)
        }
        common = set(effective[id(children[0])])
        for child in children[1:]:
            if majority:
                common.update(effective[id(child)])
            else:
                common.intersection_update(effective[id(child)])
        for key in sorted(common - {'extends'}):
            if majority:
                groups = dict[str, list[JsonValue]]()
                for child in children:
                    if key in effective[id(child)]:
                        value = effective[id(child)][key]
                        groups.setdefault(json.dumps(value, sort_keys=True), []).append(
                            value,
                        )
                values = max(groups.values(), key=len)
                if len(values) <= len(children) / 2:
                    continue
                value = values[0]
            else:
                value = effective[id(children[0])][key]
            if not any(key in child for child in children):
                continue
            if not majority and key in parent and not _same(parent[key], value):
                continue
            if not majority and any(
                not _same(effective[id(child)][key], value) for child in children
            ):
                continue
            parent_value = copy.deepcopy(parent.get(key))
            parent_had_key = key in parent
            child_values = [
                (child, copy.deepcopy(child[key])) for child in children if key in child
            ]
            parent[key] = copy.deepcopy(value)
            for child in children:
                settings = effective[id(child)]
                if key in settings and _same(settings[key], value):
                    child.pop(key, None)
                else:
                    child[key] = _override(
                        key,
                        value,
                        settings.get(key),
                        missing=key not in settings,
                    )
            try:
                new_leaves = _leaf_count(data) if majority else 0
                if majority and new_leaves >= current_leaves:
                    raise ConfigError('majority hoisting must reduce the leaf count')
                compare_projections(baseline, project_current(data))
                if majority:
                    current_leaves = new_leaves
            except ConfigError:
                if parent_had_key:
                    parent[key] = parent_value
                else:
                    parent.pop(key, None)
                for child in children:
                    child.pop(key, None)
                for child, original in child_values:
                    child[key] = original
    return data


def hoist_majorities(document: Document) -> Document:
    return hoist_presets(document, majority=True)


def consolidate_variables(document: Document) -> Document:
    data = copy.deepcopy(document)
    baseline = project_current(data)
    while True:
        previous = data
        for operation in (
            _consolidate_definitions,
            _hoist_variables,
            hoist_presets,
            hoist_majorities,
        ):
            candidate = operation(data)
            if not _same(data, candidate):
                compare_projections(baseline, project_current(candidate))
                data = candidate
        if _same(previous, data):
            return data
