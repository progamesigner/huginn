import json
import re
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from string import Formatter
from types import MappingProxyType

from app.core.localization import LOCALES

_NAME = re.compile(r'[a-z][a-z0-9_]*')


def parameter_names(template: str) -> frozenset[str]:
    names = set[str]()
    try:
        parts = tuple(Formatter().parse(template))
    except ValueError as error:
        raise ValueError('Catalog template has unmatched braces') from error
    for _, name, spec, conversion in parts:
        if name is None:
            continue
        if not _NAME.fullmatch(name) or spec or conversion:
            raise ValueError('Catalog templates allow named parameters only')
        names.add(name)
    return frozenset(names)


def validate_catalogs(catalogs: Mapping[str, object]) -> None:
    reference = None
    for catalog in catalogs.values():
        if not isinstance(catalog, dict) or not catalog:
            raise ValueError('Catalog must be a nonempty object')
        parameters = {}
        for code, template in catalog.items():
            if not isinstance(code, str) or not isinstance(template, str):
                raise TypeError('Catalog codes and templates must be text')
            parameters[code] = parameter_names(template)
        if reference is not None and reference != parameters:
            raise ValueError('Catalog codes and parameters must match')
        reference = parameters


@cache
def load_catalogs() -> Mapping[str, Mapping[str, str]]:
    catalogs = {
        locale: json.loads(
            files(__package__).joinpath('catalogs', locale + '.json').read_text(),
        )
        for locale in LOCALES
    }
    validate_catalogs(catalogs)
    return MappingProxyType(
        {key: MappingProxyType(value) for key, value in catalogs.items()},
    )
