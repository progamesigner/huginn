"""Whether a change to an agent's own config document only tightens it."""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from difflib import SequenceMatcher
from typing import Annotated, Literal

from pydantic import Field, JsonValue, ValidationError

from app.core.schema import AppValue

from .config import MAX_RULES, PermissionRule
from .entities import ConfigKind, Rule, strictness

_HARMLESS_EVENTS = ('turn', 'after_tool', 'after_reply')


class Change(AppValue):
    op: Literal['added', 'removed', 'changed', 'reordered']
    item: str
    before: JsonValue = None
    after: JsonValue = None


class Classification(AppValue):
    verdict: Literal['tightens', 'needs_approval']
    changes: tuple[Change, ...]


class ConfigChange(AppValue):
    """One proposed write of an agent's own document over `old_version`."""

    kind: ConfigKind
    document: str
    old_version: str
    old: JsonValue
    new: JsonValue


class _Permissions(AppValue):
    rules: Annotated[tuple[PermissionRule, ...], Field(max_length=MAX_RULES)] = ()


def classify(old: JsonValue, new: JsonValue, kind: ConfigKind) -> Classification:
    """`tightens` may be written at once; everything unclear needs approval.

    An absent document is `{}`; `None` is one that could not be read.
    """
    compare = _permissions if kind == 'permissions' else _entries
    result = compare(old, new, kind)
    if result is not None:
        return result
    whole = Change(op='changed', item='whole document', before=old, after=new)
    return Classification(verdict='needs_approval', changes=(whole,))


def entries(value: Mapping[str, JsonValue], kind: ConfigKind) -> JsonValue:
    """The part of a document that `classify` compares."""
    return value.get('mcpServers', {}) if kind == 'mcp' else dict(value)


def rule_diff(old: JsonValue, new: JsonValue) -> tuple[str, ...] | None:
    """Both rule lists as one ordered diff; None when either is unreadable.

    A count line comes first. A moved rule is removed at one place and added at another.
    """
    before, after = rules_of(old), rules_of(new)
    if before is None or after is None:
        return None
    lines = list[str]()
    counts = Counter[str]()
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for tag, start, end, new_start, new_end in matcher.get_opcodes():
        if tag == 'equal':
            parts = ((' ', before[start:end]),)
        else:
            parts = (('-', before[start:end]), ('+', after[new_start:new_end]))
        for mark, rules in parts:
            counts[mark] += len(rules)
            lines.extend(
                f'{mark} {rule.action} {_spelled(rule.tool)}' for rule in rules
            )
    summary = f'{counts["-"]} removed, {counts["+"]} added, {counts[" "]} unchanged'
    return (summary, *lines)


def _spelled(name: str) -> str:
    """A rule name with all but plain ASCII escaped, so no two names look alike."""
    return ''.join(
        char if '!' <= char <= '~' and char != '\\' else _escape(char) for char in name
    )


def _escape(char: str) -> str:
    units = char.encode('utf-16-be')
    return ''.join(f'\\u{units[i : i + 2].hex()}' for i in range(0, len(units), 2))


def rules_of(value: JsonValue) -> tuple[Rule, ...] | None:
    """The rules of a permissions document, or None when it is not one."""
    try:
        parsed = _Permissions.model_validate_json(json.dumps(value))
    except TypeError, ValueError, ValidationError:
        return None
    return tuple(Rule(tool=rule.tool, action=rule.action) for rule in parsed.rules)


def _permissions(
    old: JsonValue,
    new: JsonValue,
    _kind: ConfigKind,
) -> Classification | None:
    before, after = rules_of(old), rules_of(new)
    if before is None or after is None:
        return None
    old_count, new_count = Counter(before), Counter(after)
    changes = [
        *(
            Change(op='removed', item=r.tool, before=r.action)
            for r in (old_count - new_count).elements()
        ),
        *(
            Change(op='added', item=r.tool, after=r.action)
            for r in (new_count - old_count).elements()
        ),
    ]
    if not changes and before != after:
        changes.append(Change(op='reordered', item='rules'))
    # NOTE: two passes: an unchanged rule is preferred to a stricter one as the old one
    tightens = _extends(before, after, exact=True) or _extends(
        before,
        after,
        exact=False,
    )
    return Classification(
        verdict='tightens' if tightens else 'needs_approval',
        changes=tuple(changes),
    )


def _extends(before: Sequence[Rule], after: Sequence[Rule], *, exact: bool) -> bool:
    """A sufficient, linear test that first-match `after` stops all `before` stopped.

    Every old rule stays, in order, at least as strict; an inserted rule is `deny`,
    or `ask` with no old `deny` after it.
    """
    matched = 0
    inserted_ask = False
    for rule in after:
        old = before[matched] if matched < len(before) else None
        if (
            old is not None
            and rule.tool == old.tool
            and (
                rule.action == old.action
                if exact
                else strictness(rule.action) >= strictness(old.action)
            )
        ):
            if inserted_ask and old.action == 'deny':
                return False
            matched += 1
        elif rule.action == 'ask':
            inserted_ask = True
        elif rule.action != 'deny':
            return False
    return matched == len(before)


def _entries(old: JsonValue, new: JsonValue, kind: ConfigKind) -> Classification | None:
    """Named entries, as huginn.yaml writes its `hooks` and `mcp_servers`."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None
    if not all(isinstance(e, dict) for e in (*old.values(), *new.values())):
        return None
    changes = list[Change]()
    loosens = False
    for name in sorted(old.keys() | new.keys()):
        if name not in new:
            changes.append(Change(op='removed', item=name, before=old[name]))
            loosens |= kind == 'hooks' and _may_block(old[name])
        elif name not in old:
            changes.append(Change(op='added', item=name, after=new[name]))
            loosens = True
        elif _canonical(old[name]) != _canonical(new[name]):
            changes.append(
                Change(op='changed', item=name, before=old[name], after=new[name]),
            )
            loosens = True
    return Classification(
        verdict='needs_approval' if loosens else 'tightens',
        changes=tuple(changes),
    )


def _may_block(hook: JsonValue) -> bool:
    # NOTE: a reference takes its event from huginn.yaml, which is unknown here
    return (
        not isinstance(hook, dict)
        or 'ref' in hook
        or hook.get('event', 'turn') not in _HARMLESS_EVENTS
    )


def _canonical(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True)
