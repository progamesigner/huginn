import copy
from functools import cache
from types import UnionType
from typing import Annotated, TypeAliasType, TypeForm, Union, cast, get_args, get_origin

from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError
from pydantic_core import PydanticUndefined

from .equivalence import same_value
from .exceptions import ConfigError
from .loader import _normalize_media, _normalize_use, _normalize_v2
from .registry import SectionRegistry
from .schema import InheritedDefault


def _annotation(annotation: object) -> object:
    while isinstance(annotation, TypeAliasType) or get_origin(annotation) is Annotated:
        annotation = (
            annotation.__value__
            if isinstance(annotation, TypeAliasType)
            else get_args(annotation)[0]
        )
    return annotation


def _discriminator(annotation: object) -> frozenset[str]:
    while isinstance(annotation, TypeAliasType) or get_origin(annotation) is Annotated:
        if isinstance(annotation, TypeAliasType):
            annotation = annotation.__value__
            continue
        annotation, *metadata = get_args(annotation)
        for item in metadata:
            if isinstance(name := getattr(item, 'discriminator', None), str):
                return frozenset((name,))
    return frozenset()


@cache
def _adapter(annotation: object) -> TypeAdapter[object]:
    return TypeAdapter(cast(TypeForm[object], annotation))


def _validated(value: JsonValue, annotation: object) -> object:
    return _adapter(annotation).validate_python(value, strict=False)


def _equivalent(before: JsonValue, after: JsonValue, model: object) -> bool:
    try:
        return same_value(_validated(before, model), _validated(after, model))
    except ValidationError, ValueError:
        return False


def _removals(before: JsonValue, after: JsonValue, proof: JsonValue) -> JsonValue:
    if isinstance(before, dict) and isinstance(after, dict) and isinstance(proof, dict):
        result = copy.deepcopy(proof)
        for key, value in before.items():
            if key not in after:
                result.pop(key, None)
            elif key in result:
                result[key] = _removals(value, after[key], result[key])
        return result
    if (
        isinstance(before, list)
        and isinstance(after, list)
        and isinstance(proof, list)
        and len(before) == len(after) == len(proof)
    ):
        return [
            _removals(raw, result, canonical)
            for raw, result, canonical in zip(before, after, proof, strict=True)
        ]
    return copy.deepcopy(proof)


def _compress(
    value: JsonValue,
    annotation: object,
    proof: JsonValue,
    protected: frozenset[str] = frozenset(),
) -> JsonValue:
    source_annotation = annotation
    annotation = _annotation(annotation)
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        try:
            parsed = _validated(proof, source_annotation)
        except ValidationError, ValueError:
            return copy.deepcopy(value)
        if isinstance(parsed, BaseModel):
            result = _compress(
                value,
                type(parsed),
                proof,
                _discriminator(source_annotation),
            )
            return (
                result
                if _equivalent(
                    proof,
                    _removals(value, result, proof),
                    source_annotation,
                )
                else copy.deepcopy(value)
            )
        for branch in get_args(annotation):
            branch = _annotation(branch)
            if isinstance(value, list) and get_origin(branch) in (list, tuple):
                return _compress(value, branch, proof)
        return copy.deepcopy(value)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation.__pydantic_root_model__:
            return _compress(value, annotation.model_fields['root'].annotation, proof)
        if not isinstance(value, dict) or 'extends' in value:
            return copy.deepcopy(value)
        result = copy.deepcopy(value)
        canonical = (
            copy.deepcopy(proof) if isinstance(proof, dict) else copy.deepcopy(value)
        )
        for key, raw in value.items():
            field = annotation.model_fields.get(key)
            if field is None:
                continue
            child = _compress(raw, field.rebuild_annotation(), canonical.get(key, raw))
            result[key] = child
            if (
                key == 'executors'
                or key in protected
                or field.is_required()
                or any(isinstance(item, InheritedDefault) for item in field.metadata)
            ):
                continue
            if field.default_factory_takes_validated_data:
                continue
            default = field.get_default(call_default_factory=True)
            if default is PydanticUndefined:
                continue
            try:
                matches = same_value(
                    _validated(child, field.rebuild_annotation()),
                    default,
                )
            except ValidationError, ValueError:
                matches = False
            if not matches:
                continue
            candidate = {name: item for name, item in canonical.items() if name != key}
            if (
                annotation.__pydantic_decorators__.model_validators
                or annotation.__pydantic_decorators__.field_validators
            ) and not _equivalent(canonical, candidate, annotation):
                continue
            result.pop(key)
            canonical.pop(key, None)
        if (
            not same_value(result, value)
            and (
                annotation.__pydantic_decorators__.model_validators
                or annotation.__pydantic_decorators__.field_validators
            )
            and not _equivalent(proof, _removals(value, result, proof), annotation)
        ):
            return copy.deepcopy(value)
        return result
    if origin is dict and isinstance(value, dict):
        child_type = get_args(annotation)[1]
        canonical = proof if isinstance(proof, dict) else value
        return {
            key: _compress(item, child_type, canonical.get(key, item))
            for key, item in value.items()
        }
    if origin in (list, tuple) and isinstance(value, list):
        arguments = get_args(annotation)
        canonical = (
            proof if isinstance(proof, list) and len(proof) == len(value) else value
        )
        return [
            _compress(
                item,
                arguments[0]
                if len(arguments) == 1 or arguments[-1] is Ellipsis
                else arguments[index],
                canonical[index],
            )
            for index, item in enumerate(value)
        ]
    return copy.deepcopy(value)


def compress_defaults(
    document: dict[str, JsonValue],
    registry: SectionRegistry,
) -> dict[str, JsonValue]:
    result = copy.deepcopy(document)
    proof = _normalize_v2(copy.deepcopy(document))
    try:
        _normalize_media(proof)
        _normalize_use(proof)
    except ConfigError:
        pass
    for spec in registry:
        if spec.key not in document:
            continue
        raw = document[spec.key]
        canonical = proof.get(spec.key, raw)
        compressed = _compress(raw, spec.resolved, canonical)
        if (
            compressed == {}
            and not spec.required
            and _equivalent(canonical, {}, spec.resolved)
        ):
            result.pop(spec.key)
        else:
            result[spec.key] = compressed
    return result
