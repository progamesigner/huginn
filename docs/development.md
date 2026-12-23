# Development

Huginn needs Python 3.15 and [uv](https://docs.astral.sh/uv/). `uv sync` creates `.venv` with every dependency, including the provider SDKs and the development tools. Run commands inside it with `uv run <cmd>`.

## Dependencies

Dependencies go through uv. Add them with `uv add <pkg>==<version>`, always pinned to an exact version, never a floating specifier like `^` or `latest`. `pyproject.toml` states what the project wants, and `uv.lock` records the exact tree that satisfies it. Both belong in git.

## Tests

Tests run with `uv run pytest`.

| Directory | Marker | External resources |
| --- | --- | --- |
| `tests/unit/` | No marker. | None. These tests must pass without network or database. |
| `tests/architecture/` | No marker, except `test_migrations.py`, which is an integration test. | None otherwise. They enforce the import and wiring rules in [Architecture](architecture.md). |
| `tests/contract/` | No marker. | None. They compare the HTTP surface with stored snapshots. |
| `tests/integration/` | `pytestmark = pytest.mark.integration` at file level. | May require real resources (PostgreSQL, Redis, network). Deselect them with `-m 'not integration'`. |

Async tests need no decorator: `asyncio_mode = "auto"` treats every `async def test_*` as an asyncio test.

Two tests read documentation files, so a change there can fail them:

- `tests/contract/test_api_inventory.py` requires `README.md` to name exactly the endpoint paths in `tests/contract/openapi.json`. Add or remove a route in the README's endpoint table together with the route.
- `tests/unit/app/core/config/test_command.py` loads `huginn.example.yaml`, and `test_compression.py` reads its `# Default:` comments.

## Database integration tests

The database integration tests apply the Alembic migrations to a scratch database once. They then wrap each test in a transaction that is rolled back on teardown, so no test leaves state behind.

The tests resolve their database three ways, in order:

1. An explicit `HUGINN_DATABASE_URL`.
2. Otherwise, a throwaway `postgres:18` container started via [testcontainers](https://testcontainers.com/) when Docker is reachable. This is the CI path.
3. Otherwise, they skip.

Tests that need Redis resolve `HUGINN_REDIS_URL` the same way, with a `redis:8` container.

So locally, with Docker available, `uv run pytest -m integration` just works: the containers are created and torn down automatically.

To run them against your own PostgreSQL instead of a spun container, set the URL explicitly:

```sh
HUGINN_DATABASE_URL=postgresql+asyncpg://huginn:huginn@localhost:5432/huginn_test uv run pytest -m integration
```

## Migrations

Migrations are organized under `migrations/<domain>/revisions/`. Each domain maps to one fixed `(database connection, PostgreSQL schema)` pair in `migrations/env.py`.

The current lineage lives in `migrations/default/revisions/`. Its revisions explicitly target the `public` schema and store their history in `public.migrations`. Apply it against `HUGINN_DATABASE_URL` with:

```sh
uv run alembic upgrade default@head
uv run alembic downgrade default@base
```

A future domain or schema gets its own revision directory, root branch label, and version-table schema. Add that directory to Alembic `version_locations`; do not select the target through runtime `-x database` or `-x schema` arguments.

## Type checks

Types are checked with `uv run ty check`. All rules run at error severity.

## Reproducing CI locally

CI runs four jobs: `lint`, `test`, `integration` and `docker`. The `lint` check runs every pre-commit hook on every file (ruff, yamlfmt, taplo, `ty`, import-linter and the lock check), and a hook that changes a file fails it. `test` runs `uv run pytest -m 'not integration'`, `integration` runs `uv run pytest -m integration`, and `docker` builds the image and runs its entrypoints. To reproduce lint and the unit tests before pushing:

```sh
uv run pre-commit run --all-files && uv run pytest -m 'not integration'
```
