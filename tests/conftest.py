import pytest

# NOTE: pytest only discovers fixtures outside conftest modules when registered as plugins.
pytest_plugins = [
    'tests.fixtures.database',
    'tests.fixtures.environment',
    'tests.fixtures.http',
    'tests.fixtures.redis',
]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption('--shard', nargs=2, type=int, metavar=('INDEX', 'TOTAL'))


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    if shard := config.getoption('shard'):
        index, total = shard
        if not 0 <= index < total:
            raise pytest.UsageError('expected 0 <= shard index < total')
        # Spread slow parametrized tests across runners after marker selection.
        selected = items[index::total]
        del items[index::total]
        config.hook.pytest_deselected(items=items)
        items[:] = selected
