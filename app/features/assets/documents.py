"""Parsing of configuration documents; `${VAR}` stays literal text."""

import json
import math
import re

from pydantic import JsonValue, TypeAdapter

MAX_DEPTH = 32
_JSON = TypeAdapter(JsonValue)
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')


def _fenced_json(content: str) -> str:
    found = list[str]()
    opened = None
    lines = list[str]()
    for line in content.splitlines():
        match = _FENCE.match(line)
        if opened is None:
            if match:
                opened = match[1], match[2].split()[:1] == ['json']
                lines = []
        elif match and match[1].startswith(opened[0]) and not match[2].strip():
            if opened[1]:
                found.append('\n'.join(lines))
            opened = None
        else:
            lines.append(line)
    if opened is not None or len(found) != 1:
        raise ValueError('expected exactly one closed fenced json block')
    return found[0]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON key')
    return result


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('JSON number must be finite')
    return value


def _depth(value: JsonValue) -> int:
    deepest = 0
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict | list):
            deepest = max(deepest, depth)
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return deepest


def parse_document(path: str, content: str, *, max_bytes: int) -> dict[str, JsonValue]:
    """The JSON object in a `.json` file or in the one json block of a `.md` note."""
    if len(content.encode()) > max_bytes:
        raise ValueError('document is too large')
    text = _fenced_json(content) if path.casefold().endswith('.md') else content
    try:
        value = _JSON.validate_python(
            json.loads(
                text,
                object_pairs_hook=_unique,
                parse_float=_finite,
                parse_constant=_finite,
            ),
        )
    except RecursionError as error:
        raise ValueError('JSON is nested too deeply') from error
    if isinstance(value, dict) and _depth(value) <= MAX_DEPTH:
        return value
    raise ValueError(f'JSON must be an object nested at most {MAX_DEPTH} deep')
