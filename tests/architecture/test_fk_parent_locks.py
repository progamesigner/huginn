import io
import re
import tokenize
from collections.abc import Sequence
from pathlib import Path

import pytest

# Canonical blocking order is chat -> conversation -> run/interaction.
# Out-of-order locks must never wait: use SKIP LOCKED, NOWAIT, or a try advisory lock.
# Claim reserves each run in a savepoint; unavailable parent locks roll it back before skipping.
LOCK_EXCEPTIONS = (
    (
        'app/features/runs/repositories/repository.py',
        'RunRepository._prune',
        'DELETE candidates must exclude FK KEY SHARE holders before DELETE upgrades the lock.',
    ),
    (
        'app/features/blobs/repositories/repository.py',
        'BlobRepository.prune',
        'Live retention reserves delete candidates with SKIP LOCKED; dry runs remain unlocked.',
    ),
)
_IGNORED = {
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.COMMENT,
}


def _owners(tokens: Sequence[tokenize.TokenInfo]) -> list[str]:
    scopes = list[tuple[int, str]]()
    owners = []
    level = 0
    pending = None
    for index, token in enumerate(tokens):
        if token.type == tokenize.INDENT:
            level += 1
            if pending is not None:
                scopes.append((level, pending))
                pending = None
        elif token.type == tokenize.DEDENT:
            level -= 1
            while scopes and scopes[-1][0] > level:
                scopes.pop()
        elif token.type == tokenize.NAME and token.string in {'class', 'def'}:
            pending = tokens[index + 1].string
        owners.append('.'.join(name for _, name in scopes))
    return owners


def _arguments(tokens: Sequence[tokenize.TokenInfo]) -> list[list[tokenize.TokenInfo]]:
    arguments = list[list[tokenize.TokenInfo]]()
    current = list[tokenize.TokenInfo]()
    depth = 0
    for token in tokens:
        if token.type in _IGNORED:
            continue
        if token.type == tokenize.OP:
            if token.string in {'(', '[', '{'}:
                depth += 1
            elif token.string in {')', ']', '}'}:
                depth -= 1
            elif token.string == ',' and depth == 0:
                arguments.append(current)
                current = list[tokenize.TokenInfo]()
                continue
        current.append(token)
    if current:
        arguments.append(current)
    return arguments


def _lock_sites(source: str) -> list[tuple[int, str, str]]:
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    owners = _owners(tokens)
    sites = []
    for index, token in enumerate(tokens):
        if token.type in {tokenize.STRING, tokenize.FSTRING_MIDDLE} and re.search(
            r'FOR(?:\s|\\[nrt])+UPDATE',
            token.string,
            re.IGNORECASE,
        ):
            sites.append((token.start[0], owners[index], 'FOR UPDATE in a string'))
        if token.type != tokenize.NAME or token.string not in {
            'get',
            'with_for_update',
        }:
            continue
        opening = index + 1
        while opening < len(tokens) and tokens[opening].type in _IGNORED:
            opening += 1
        if opening == len(tokens) or tokens[opening].string != '(':
            continue
        closing, depth = opening + 1, 1
        while closing < len(tokens) and depth:
            item = tokens[closing]
            if item.type == tokenize.OP:
                depth += (item.string == '(') - (item.string == ')')
            closing += 1
        assert depth == 0, 'unterminated call'
        body = tokens[opening + 1 : closing - 1]
        arguments = _arguments(body)
        if any(item.type == tokenize.OP and item.string == '**' for item in body):
            sites.append(
                (
                    token.start[0],
                    owners[index],
                    '** kwargs in a get/with_for_update call',
                ),
            )
        if token.string == 'with_for_update':
            if not any(
                [item.string for item in arg] == ['key_share', '=', 'True']
                for arg in arguments
            ):
                sites.append(
                    (
                        token.start[0],
                        owners[index],
                        'with_for_update lacks literal key_share=True',
                    ),
                )
        else:
            for arg in arguments:
                if len(arg) < 3 or [item.string for item in arg[:2]] != [
                    'with_for_update',
                    '=',
                ]:
                    continue
                value = ''.join(item.string for item in arg[2:])
                if value not in {'None', 'False'} and not re.fullmatch(
                    r"\{(['\"])key_share\1:True,?\}(?:if[A-Za-z_]\w*elseNone)?",
                    value,
                ):
                    sites.append(
                        (
                            token.start[0],
                            owners[index],
                            'get lock options are not a literal no-key-update mode',
                        ),
                    )
    return sites


def unsafe_locks(source: str, path: str) -> list[str]:
    allowed = {(entry_path, function) for entry_path, function, _ in LOCK_EXCEPTIONS}
    return [
        f'{path}:{line} {function}: {reason}'
        for line, function, reason in _lock_sites(source)
        if (path, function) not in allowed
    ]


def test_app_row_locks_require_literal_no_key_update_or_reviewed_exception() -> None:
    root = Path(__file__).parents[2]
    violations = []
    for path in sorted((root / 'app').rglob('*.py')):
        violations.extend(
            unsafe_locks(path.read_text(), path.relative_to(root).as_posix()),
        )
    assert not violations, '\n'.join(violations)
    for path, function, reason in LOCK_EXCEPTIONS:
        assert reason.strip()
        assert any(
            owner == function for _, owner, _ in _lock_sites((root / path).read_text())
        ), (path, function)


@pytest.mark.parametrize(
    'source',
    [
        "text(f'{parent_query.text} FOR UPDATE')",
        'text("SELECT id FROM chat" + " FOR UPDATE")',
        "session.get(parent, identifier, **{'with_for_update': True})",
        'select(parent).with_for_update(**options)',
        'select(parent).with_for_update(key_share=True, **options)',
        'select(parent).with_for_update(skip_locked=True)',
        'select(parent).with_for_update(note="key_share=True")',
        'session.get(parent, identifier, with_for_update=True)',
        'text("select id from chat for\\nupdate")',
    ],
)
def test_guard_rejects_bypasses_and_unreviewed_locks(source: str) -> None:
    assert unsafe_locks(source, 'app/example.py')


@pytest.mark.parametrize(
    'source',
    [
        'select(parent).with_for_update(key_share=True, skip_locked=True)',
        'select(parent).with_for_update(key_share=True, nowait=True)',
        "session.get(parent, identifier, with_for_update={'key_share': True} if for_update else None)",
        'session.get(parent, identifier, with_for_update=None)',
        'text("SELECT id FROM chat FOR NO KEY UPDATE")',
        '# FOR UPDATE is mentioned only in a comment',
    ],
)
def test_guard_accepts_literal_compatible_locks(source: str) -> None:
    assert not unsafe_locks(source, 'app/example.py')


def test_delete_lock_exception_requires_exact_path_and_qualified_function() -> None:
    path, function, _ = LOCK_EXCEPTIONS[0]
    source = 'class RunRepository:\n    async def _prune(self):\n        select(parent).with_for_update(skip_locked=True)\n'
    assert not unsafe_locks(source, path)
    assert unsafe_locks(source, 'app/another_repository.py')
    assert unsafe_locks(source.replace('_prune', 'claim'), path)
    assert function == 'RunRepository._prune'
