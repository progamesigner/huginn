import ast
import re
from pathlib import Path


def test_runtime_history_has_no_legacy_turn_or_part_access() -> None:
    root = Path(__file__).parents[2] / 'app'
    violations = []
    for path in root.rglob('*.py'):
        if path.name == 'sqlalchemy.py':
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {'TurnRecord', 'PartRecord'}:
                violations.append(f'{path.relative_to(root)}:{node.lineno}: {node.id}')
            if isinstance(node, ast.Attribute) and node.attr in {
                'append_turn',
                'apply_compaction',
                'remember_push',
            }:
                violations.append(
                    f'{path.relative_to(root)}:{node.lineno}: {node.attr}',
                )
    assert not violations, '\n'.join(violations)


def test_app_never_references_legacy_tables() -> None:
    root = Path(__file__).parents[2] / 'app'
    violations = []
    for path in root.rglob('*.py'):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            match node:
                case (
                    ast.Assign(
                        targets=[ast.Name(id='__tablename__')],
                        value=ast.Constant(value=str() as name),
                    )
                    | ast.Call(
                        func=ast.Name(id='table' | 'Table' | 'ForeignKey'),
                        args=[ast.Constant(value=str() as name), *_],
                    )
                ):
                    if re.match(r'(?:public\.)?legacy_', name):
                        violations.append(f'{path.relative_to(root)}:{node.lineno}')
                case ast.Constant(value=str() as sql):
                    if re.search(
                        r'\b(?:FROM|JOIN|INTO|UPDATE|TABLE|REFERENCES)\s+(?:public\.)?legacy_\w+',
                        sql,
                        re.IGNORECASE,
                    ):
                        violations.append(f'{path.relative_to(root)}:{node.lineno}')
                case _:
                    pass  # other nodes cannot name a table
    assert not violations, '\n'.join(violations)
