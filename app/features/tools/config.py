from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from functools import reduce
from operator import getitem, or_
from types import GenericAlias
from typing import Annotated, Any, TypeForm, cast

from pydantic import (
    BaseModel,
    Discriminator,
    Field,
    JsonValue,
    PrivateAttr,
    RootModel,
    Tag,
    TypeAdapter,
    ValidationError,
    create_model,
)

from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.features.agents.config import AGENTS, BindingSource

from .exceptions import (
    InvalidToolOverlayError,
    UnknownToolError,
    UnknownToolKindError,
    UnknownToolReferenceError,
)
from .registry import ToolRegistry


class ToolConfig(ConfigValue):
    kind: Annotated[str, Field()]
    description: Annotated[str | None, Field()] = None


class ToolConfigList(RootModel[dict[str, ToolConfig]]):
    _implicit: set[str] = PrivateAttr(default_factory=set)


def _build_tools_config(registry: ToolRegistry) -> type[BaseModel]:
    element = _tool_config_element(registry.config_models)
    # ty reads create_model keywords as type expressions; this field type exists only at runtime
    fields = dict[str, Any]({'root': (GenericAlias(dict, (str, element)), ...)})
    return create_model(
        'ToolConfigList',
        __base__=ToolConfigList,
        **fields,
    )


def _check_overlay(
    registry: ToolRegistry,
    kind: str,
    params: Mapping[str, JsonValue],
    inject: Mapping[str, JsonValue],
) -> str | None:
    if shared := set(params) & set(inject):
        return f'params and inject cannot share keys: {", ".join(sorted(shared))}'

    model = registry.params_model(kind)
    fields = model.model_fields if model is not None else {}

    for source, overlay in (('params', params), ('inject', inject)):
        for key, value in overlay.items():
            if key not in fields:
                available = ', '.join(sorted(fields)) or 'none'
                return (
                    f'{source} references unknown parameter {key!r}; '
                    f'available: {available}'
                )

            problem = _type_problem(fields[key].rebuild_annotation(), value)
            if problem is not None:
                return f'{source}.{key}: {problem}'

    return None


def _check_bindings(
    registry: ToolRegistry,
    kind: str,
    params: Mapping[str, JsonValue],
    bind: Mapping[str, BindingSource],
) -> str | None:
    if shared := set(params) & set(bind):
        return f'params and bind cannot share keys: {", ".join(sorted(shared))}'

    model = registry.params_model(kind)
    fields = model.model_fields if model is not None else {}
    for key in bind:
        if key not in fields:
            available = ', '.join(sorted(fields)) or 'none'
            return f'bind references unknown parameter {key!r}; available: {available}'

    return None


def _describe_tools(config: HuginnConfig) -> list[str]:
    section = config.section(TOOLS)
    entries = ', '.join(
        f'{name} ({tool.kind}{", implicit" if name in section._implicit else ""})'
        for name, tool in sorted(section.root.items())
    )
    return [f'tools: {entries or "none"}']


def _tagged(kind: str, model: type[BaseModel]) -> TypeForm[BaseModel]:
    return cast(TypeForm[BaseModel], getitem(Annotated, (model, Tag(kind))))


def _tool_config_element(
    configs: dict[str, type[BaseModel] | None],
) -> TypeForm[BaseModel]:
    # NOTE: the parse model is built from the registry
    if not configs:
        return ToolConfig

    models = tuple(
        _tagged(kind, model or ToolConfig) for kind, model in configs.items()
    )
    return _discriminated(models)


def _discriminated(models: tuple[TypeForm[BaseModel], ...]) -> TypeForm[BaseModel]:
    # NOTE: ty rejects variables in Annotated type expressions, so subscribe through getitem.
    union = reduce(
        cast(
            Callable[[TypeForm[BaseModel], TypeForm[BaseModel]], TypeForm[BaseModel]],
            or_,
        ),
        models,
    )
    return cast(
        TypeForm[BaseModel],
        getitem(Annotated, (union, Discriminator(_tool_kind))),
    )


def _tool_kind(value: object) -> str | None:
    match value:
        case {'kind': str(kind)} | object(kind=str(kind)):
            return kind
        case _:
            return None


def _type_problem(annotation: TypeForm[object], value: JsonValue) -> str | None:
    try:
        TypeAdapter(annotation).validate_python(value)
    except ValidationError as error:
        return '; '.join(item['msg'] for item in error.errors())

    return None


def _validate_agent_tool_refs(config: HuginnConfig, registry: ToolRegistry) -> None:
    configured = config.section(TOOLS).root

    for agent_name, agent in config.section(AGENTS).root.items():
        for name in agent.group.tools:
            if name not in configured or configured[name].kind not in {
                'fetch',
                'websearch',
            }:
                raise UnknownToolReferenceError(
                    f'agents.{agent_name}.group.tools requires configured fetch or websearch tools',
                )
        for index, ref in enumerate(agent.tools):
            base = f'agents.{agent_name}.tools[{index}]'
            if ref.name not in configured:
                if ref.name not in registry.config_models:
                    available = ', '.join(sorted(configured)) or 'none'
                    raise UnknownToolReferenceError(
                        f'{base}.name: unknown tool {ref.name!r}; available: {available}',
                    )
                model = registry.config_models[ref.name] or ToolConfig
                if any(
                    field.is_required()
                    for name, field in model.model_fields.items()
                    if name != 'kind'
                ):
                    raise UnknownToolReferenceError(
                        f'{base}.name: tool kind {ref.name!r} needs settings; '
                        'declare it under tools',
                    )
                configured[ref.name] = cast(
                    ToolConfig,
                    model.model_validate({'kind': ref.name}),
                )
                config.section(TOOLS)._implicit.add(ref.name)

            problem = _check_overlay(
                registry,
                configured[ref.name].kind,
                ref.params,
                ref.inject,
            )
            problem = problem or _check_bindings(
                registry,
                configured[ref.name].kind,
                ref.params,
                ref.bind,
            )
            if problem is not None:
                raise InvalidToolOverlayError(f'{base}: {problem}')


def _validate_tools(config: HuginnConfig, registry: ToolRegistry) -> None:
    for name, tool in config.section(TOOLS).root.items():
        try:
            registry.get(tool.kind)
        except UnknownToolError as error:
            raise UnknownToolKindError(f'tools.{name}.kind: {error}') from error


def _validate_tool_section(config: HuginnConfig, registry: ToolRegistry) -> None:
    _validate_tools(config, registry)
    _validate_agent_tool_refs(config, registry)


def build_sections(
    registry: Callable[[], ToolRegistry],
) -> Iterator[SectionSpec[BaseModel]]:
    # NOTE: the thunk and validator read the registry lazily, once it is collected
    yield replace(
        TOOLS,
        thunk=lambda: _build_tools_config(registry()),
        validate=lambda config: _validate_tool_section(config, registry()),
    )


TOOLS = SectionSpec(
    'tools',
    ToolConfigList,
    describe=_describe_tools,
)
