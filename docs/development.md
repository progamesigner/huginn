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

When changing the README or example config, check these tests.

- `tests/contract/test_api_inventory.py` requires `README.md` to name exactly the endpoint paths in `tests/contract/openapi.json`. Add or remove a route in the README's endpoint table together with the route.
- `tests/unit/app/core/config/test_command.py` loads `huginn.example.yaml`, and `test_compression.py` reads its `# Default:` comments.

## Database integration tests

Run `uv run pytest -m integration` with Docker available. The shared fixtures use `HUGINN_DATABASE_URL` for PostgreSQL and `HUGINN_REDIS_URL` for Redis. For each missing URL, [testcontainers](https://testcontainers.com/) starts a disposable `postgres:18` or `redis:8` container as needed. If a service has no configured URL and Docker is unavailable, pytest skips tests that need it. The PostgreSQL crash tests always need Docker because they kill and restart their own server.

Use dedicated test instances for both services. The `session` fixture applies migrations once per test run and rolls back each test's transaction. Migration tests also create and drop databases, including templates named `huginn_tpl_<revision>`, so the PostgreSQL role needs permission to do both.

This example uses a local PostgreSQL test database.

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

CI runs integration tests on 12 runners, each with its own PostgreSQL and Redis containers. To reproduce shard 8, run `uv run pytest -m integration --shard 8 12 --durations=10`. Shards start at zero and take every twelfth test in collection order. Omit `--shard 8 12` to run them all.

The Docker job builds the image and runs its entrypoints. To reproduce the lint and unit test jobs, run the following commands. A hook that changes a file fails the lint job.

```sh
uv run pre-commit run --all-files && uv run pytest -m 'not integration'
```
