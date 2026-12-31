from collections.abc import Callable, Mapping
from functools import reduce
from operator import getitem, or_
from types import GenericAlias
from typing import Annotated, Any, TypeForm, cast

from pydantic import BaseModel, ConfigDict, Discriminator, Tag, create_model


class ConfigValue(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')


def registry_config(
    base: type[BaseModel],
    default: type[BaseModel],
    configs: Mapping[str, type[BaseModel] | None],
    discriminator: Callable[[object], str | None],
) -> type[BaseModel]:
    element = default
    if configs:
        # ty rejects variables in Annotated type expressions, so subscribe through getitem.
        models = (
            getitem(Annotated, (model or default, Tag(kind)))
            for kind, model in configs.items()
        )
        union = reduce(cast(Callable[[Any, Any], Any], or_), models)
        element = cast(
            TypeForm[BaseModel],
            getitem(Annotated, (union, Discriminator(discriminator))),
        )
    fields = dict[str, Any]({'root': (GenericAlias(dict, (str, element)), ...)})
    return create_model(
        base.__name__,
        __base__=base,
        __module__=base.__module__,
        **fields,
    )
