from importlib import import_module

import pytest
from sqlalchemy.sql.selectable import TableClause

from app.core.records import AppRecord
from tests.helpers.records import mapped_tables


@pytest.mark.parametrize(
    'module_name',
    [
        'app.features.runs.repositories.repository',
        'app.features.runs.repositories.schedules',
        'app.features.runs.repositories.tasks',
        'app.features.tasks.repositories',
        'app.features.triggers.repositories.deliveries',
        'app.features.interactions.repositories',
    ],
)
def test_core_table_definitions_match_the_declared_schema(module_name: str) -> None:
    mapped_tables()
    module = import_module(module_name)
    definitions = [
        value for value in vars(module).values() if isinstance(value, TableClause)
    ]
    assert definitions, f'{module_name} declared no Core table'
    for definition in definitions:
        assert definition.name in AppRecord.metadata.tables
        declared = AppRecord.metadata.tables[definition.name]
        assert set(definition.c.keys()) <= set(declared.c.keys()), (
            f'{module_name}: {definition.name} references undeclared columns '
            f'{set(definition.c.keys()) - set(declared.c.keys())}'
        )
