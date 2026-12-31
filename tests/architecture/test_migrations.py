from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, column, insert, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.sql import table as light_table

from app.contracts.runs import RunOrigin
from app.core.records import AppRecord
from tests.helpers.records import mapped_tables

type Constraint = tuple[str, str, str, str]

# NOTE: the history check reads the revision files only, so it is marked per test
# rather than for the module and still runs where there is no database
_integration = pytest.mark.integration

# NOTE: mirrors _VERSION_TABLE in migrations/default/env.py, which cannot be imported
# because importing it runs the migrations
_VERSION_TABLE = 'migrations'
_LAST_REVERSIBLE = '4d5e6f7a8b23'
# Alembic compares a CHECK constraint's name but never its expression, so a rewritten
# predicate is invisible to autogenerate. Rather than diff expression text -- which
# PostgreSQL rewrites on the way in, casts and parentheses and all -- build the declared
# model into a throwaway schema and let the server normalise both sides for us.
_MIRROR_SCHEMA = 'declared'
# NOTE: cast contype because asyncpg hands PostgreSQL's "char" back as bytes
_CONSTRAINTS = """
select n.nspname, c.conrelid::regclass::text, c.conname, c.contype::text,
       pg_get_constraintdef(c.oid)
from pg_constraint c join pg_namespace n on n.oid = c.connamespace
where n.nspname = any(:schemas) and c.contype in ('c', 'f', 'p', 'u')
"""
# Everything a migration can leave behind, not just tables. Naming no object and no
# kind is the point: an enum, a sequence, a view or a function that upgrade creates and
# downgrade forgets shows up as an addition to this set whatever it is called. Indexes
# and TOAST tables are omitted because they only ever exist as part of a table.
_OBJECTS = """
select 'relation:' || c.relkind::text, c.relname
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind in ('r', 'p', 'v', 'm', 'S', 'c', 'f')
union all
select 'type:' || t.typtype::text, t.typname
from pg_type t join pg_namespace n on n.oid = t.typnamespace
where n.nspname = 'public' and t.typtype in ('e', 'd')
union all
select 'routine', p.proname
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'public'
union all
select 'extension', extname from pg_extension
"""


def _drift(connection: Connection) -> list[object]:
    # NOTE: alembic compares types by default but not server defaults, and this has to
    # catch both; it deliberately ignores its own version table
    context = MigrationContext.configure(
        connection,
        opts={
            'version_table': _VERSION_TABLE,
            'compare_server_default': True,
        },
    )
    return cast(list[object], compare_metadata(context, AppRecord.metadata))


def _migrate(connection: Connection, direction: str, revision: str) -> None:
    # NOTE: env.py picks the live connection up from attributes and drives in-process
    config = Config(toml_file='pyproject.toml')
    config.attributes['connection'] = connection
    if direction == 'up':
        command.upgrade(config, revision)
    else:
        command.downgrade(config, revision)


async def _drive(engine: AsyncEngine, direction: str, revision: str) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(_migrate, direction, revision)


_TEMPLATES = set[str]()


def _db_url(database_url: str, name: str) -> str:
    return (
        make_url(database_url).set(database=name).render_as_string(hide_password=False)
    )


@asynccontextmanager
async def _cloned_db(database_url: str, revision: str) -> AsyncGenerator[AsyncEngine]:
    # Clone a cached migrated template DB instead of replaying every revision from base.
    template = f'huginn_tpl_{revision}'
    clone = f'huginn_mig_{uuid4().hex[:12]}'
    admin = create_async_engine(database_url, isolation_level='AUTOCOMMIT')
    try:
        if template not in _TEMPLATES:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{template}"'))
                await conn.execute(
                    text(f'CREATE DATABASE "{template}" TEMPLATE template0'),
                )
            tpl_engine = create_async_engine(_db_url(database_url, template))
            try:
                await _drive(tpl_engine, 'up', revision)
            finally:
                await tpl_engine.dispose()
            _TEMPLATES.add(template)
        async with admin.connect() as conn:
            await conn.execute(
                text(f'CREATE DATABASE "{clone}" TEMPLATE "{template}"'),
            )
        engine = create_async_engine(_db_url(database_url, clone))
        try:
            yield engine
        finally:
            await engine.dispose()
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{clone}" WITH (FORCE)'))
        await admin.dispose()


async def _drifted(engine: AsyncEngine) -> list[object]:
    async with engine.connect() as connection:
        return await connection.run_sync(_drift)


async def _public_objects(engine: AsyncEngine) -> set[tuple[str, str]]:
    async with engine.connect() as connection:
        result = await connection.execute(text(_OBJECTS))
        return {(row[0], row[1]) for row in result if row[1] != _VERSION_TABLE}


async def _public_tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        result = await connection.execute(
            text("select tablename from pg_tables where schemaname = 'public'"),
        )
        return {row[0] for row in result}


def _build_mirror(connection: Connection) -> None:
    connection.execute(text(f'create schema {_MIRROR_SCHEMA}'))
    # NOTE: the convention has to come along or every unnamed constraint is renamed
    mirror = MetaData(
        schema=_MIRROR_SCHEMA,
        naming_convention=AppRecord.metadata.naming_convention,
    )
    for table in AppRecord.metadata.tables.values():
        table.to_metadata(mirror, schema=_MIRROR_SCHEMA)
    mirror.create_all(connection)


def _read_constraints(
    connection: Connection,
    tables: frozenset[str],
) -> dict[str, set[Constraint]]:
    rows = connection.execute(
        text(_CONSTRAINTS).bindparams(schemas=['public', _MIRROR_SCHEMA]),
    ).all()
    sides = {'public': set[Constraint](), _MIRROR_SCHEMA: set[Constraint]()}
    for schema, relation, name, kind, definition in rows:
        table = relation.removeprefix(f'{_MIRROR_SCHEMA}.').strip('"')
        if table in tables:
            sides[schema].add(
                (table, name, kind, definition.replace(f'{_MIRROR_SCHEMA}.', '')),
            )
    return sides


@_integration
async def test_declared_constraint_definitions_match_the_migrated_schema(
    database_url: str,
) -> None:
    tables = mapped_tables()
    engine = create_async_engine(database_url)
    try:
        await _drive(engine, 'up', 'default@head')
        async with engine.begin() as connection:
            await connection.run_sync(_build_mirror)
        try:
            async with engine.connect() as connection:
                sides = await connection.run_sync(_read_constraints, tables)
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    text(f'drop schema {_MIRROR_SCHEMA} cascade'),
                )
    finally:
        await engine.dispose()

    migrated, declared = sides['public'], sides[_MIRROR_SCHEMA]

    assert declared, 'the mirror declared no constraint; the check would be vacuous'
    assert migrated - declared == set(), (
        'the migrated schema has constraints the ORM does not declare:\n'
        + '\n'.join(repr(entry) for entry in sorted(migrated - declared))
    )
    assert declared - migrated == set(), (
        'the ORM declares constraints the migrated schema does not have:\n'
        + '\n'.join(repr(entry) for entry in sorted(declared - migrated))
    )


@_integration
async def test_the_orm_matches_the_migrated_schema(database_url: str) -> None:
    assert mapped_tables()

    engine = create_async_engine(database_url)
    try:
        await _drive(engine, 'up', 'default@head')
        drift = await _drifted(engine)
    finally:
        await engine.dispose()

    assert not drift, 'the ORM and the migrated schema disagree:\n' + '\n'.join(
        repr(entry) for entry in drift
    )


@_integration
async def test_migration_upgrade_downgrade_upgrade_roundtrip(database_url: str) -> None:
    tables = mapped_tables()
    async with _cloned_db(database_url, 'base') as engine:
        baseline = await _public_objects(engine)

        await _drive(engine, 'up', _LAST_REVERSIBLE)
        assert tables <= await _public_tables(engine)

        await _drive(engine, 'down', 'default@base')
        remaining = await _public_tables(engine)
        leftovers = await _public_objects(engine) - baseline

        # NOTE: naming no table keeps this honest as schemas are added; the version
        # table is alembic's own and downgrading to base deliberately leaves it
        assert not (tables & remaining)
        assert remaining <= {_VERSION_TABLE}
        assert not leftovers, 'downgrade left objects behind:\n' + '\n'.join(
            f'{kind} {name}' for kind, name in sorted(leftovers)
        )

        await _drive(engine, 'up', 'default@head')
        assert tables <= await _public_tables(engine)

        # NOTE: a downgrade that does not fully undo itself shows up here rather than
        # as a missing table -- the re-upgrade has to land back on the declared schema
        assert not await _drifted(engine)


@_integration
async def test_shared_history_migration_merges_agent_conversations_without_losing_turns(
    database_url: str,
) -> None:
    quick_conversation = UUID(int=1)
    deep_conversation = UUID(int=2)
    quick_turn = UUID(int=11)
    summary_turn = UUID(int=12)
    deep_turn = UUID(int=13)
    async with _cloned_db(database_url, '38d458bfb6ac') as engine:
        async with engine.begin() as connection:
            for id_, agent in (
                (quick_conversation, 'quick'),
                (deep_conversation, 'deep'),
            ):
                await connection.execute(
                    text(
                        """
                        insert into conversations
                            (id, channel, chat_id, agent, created_at, updated_at,
                             compact_version)
                        values (:id, 'telegram', '42', :agent, now(), now(), 0)
                        """,
                    ),
                    {'id': id_, 'agent': agent},
                )
            for id_, conversation in (
                (quick_turn, quick_conversation),
                (summary_turn, quick_conversation),
                (deep_turn, deep_conversation),
            ):
                await connection.execute(
                    text(
                        'insert into turns (id, conversation_id) '
                        'values (:id, :conversation)',
                    ),
                    {'id': id_, 'conversation': conversation},
                )
            await connection.execute(
                text(
                    """
                    insert into parts (id, turn_id, seq, role, kind, payload)
                    values (:id, :turn, 0, 'assistant', 'summary', '{}'::jsonb)
                    """,
                ),
                {'id': UUID(int=21), 'turn': summary_turn},
            )
            await connection.execute(
                text(
                    'update conversations set summarized_through_turn_id = :turn '
                    'where id = :conversation',
                ),
                {'turn': quick_turn, 'conversation': quick_conversation},
            )

        await _drive(engine, 'up', '9bfc8f1d6d51')
        async with engine.connect() as connection:
            conversations = (
                await connection.execute(
                    text(
                        'select id, compact_version, summarized_through_turn_id '
                        "from conversations where channel = 'telegram' and chat_id = '42'",
                    ),
                )
            ).all()
            turns = (
                await connection.execute(
                    text(
                        'select id, conversation_id, agent from turns '
                        'where conversation_id = :conversation order by id',
                    ),
                    {'conversation': quick_conversation},
                )
            ).all()

        assert conversations == [(quick_conversation, 1, None)]
        assert turns == [
            (quick_turn, quick_conversation, 'quick'),
            (deep_turn, quick_conversation, 'deep'),
        ]


# NOTE: the last revision v0.10.0 shipped; v0.11.0 upgrades databases standing here
_V0_10 = 'd4e5f6a7b804'
_V0_10_RUN = (
    """
    insert into conversation (id, channel, chat_id, created_at, updated_at)
    values (:conversation, 'doraemon', '42', now(), now())
    """,
    """
    insert into agent_run
        (id, conversation_id, agent, runtime_kind, kind, session_mode, status,
         workspace_key, prompt, timeout_s, created_by, created_at, updated_at)
    values (:run, :conversation, 'scout', 'runner', 'dev', 'shared', 'running',
            :workspace, 'go', 1800, 'agent:scout', now(), now())
    """,
    """
    insert into agent_run_executor (id, agent_run_id, position, executor)
    values (:executor, :run, 0, 'workstation/codex/main')
    """,
    """
    insert into agent_run_attempt
        (id, agent_run_id, number, runner, executor, status, token_hash,
         lease_until, deadline_at)
    values (:attempt, :run, 1, 'workstation', 'workstation/codex/main', 'running',
            '\\x00'::bytea, now(), now() + interval '1 hour')
    """,
    """
    insert into agent_run_steer (id, agent_run_id, text, created_at)
    values (:steer, :run, 'also lint', now())
    """,
    """
    insert into blob (id, sha256, mime, size_bytes, data, kind, created_at)
    values (:blob, 'spec', 'text/plain', 4, 'spec'::bytea, 'document', now())
    """,
    """
    insert into blob_grant (id, blob_id, owner, filename, created_at)
    values (:grant, :blob, :owner, 'spec.txt', now())
    """,
    """
    insert into conversation_anchor
        (id, conversation_id, external_message_id, kind, agent_run_id, created_at)
    values (:anchor, :conversation, 'msg:1', 'run_result', :run, now())
    """,
)
_V0_10_COUNTS = """
select (select count(*) from agent_run), (select count(*) from agent_run_executor),
       (select count(*) from agent_run_attempt), (select count(*) from agent_run_steer),
       (select count(*) from blob_grant), (select count(*) from conversation_anchor)
"""


@_integration
async def test_v0_11_upgrades_a_v0_10_database_with_runs_and_grants_in_place(
    database_url: str,
) -> None:
    ids = {
        name: str(UUID(int=index))
        for index, name in enumerate(
            (
                'conversation',
                'run',
                'executor',
                'attempt',
                'steer',
                'blob',
                'grant',
                'anchor',
                'progress',
            ),
            start=31,
        )
    }
    ids |= {'workspace': f'conv:{ids["conversation"]}', 'owner': f'run:{ids["run"]}'}
    async with _cloned_db(database_url, _V0_10) as engine:
        async with engine.begin() as connection:
            for statement in _V0_10_RUN:
                await connection.execute(text(statement), ids)

        await _drive(engine, 'up', 'e5f6a7b8c905')
        async with engine.begin() as connection:
            assert (await connection.execute(text(_V0_10_COUNTS))).one() == (
                1,
                1,
                1,
                1,
                1,
                1,
            )
            # NOTE: a run queued before v0.11.0 keeps the fixed 45s claim window it had
            window = await connection.execute(
                text('select claim_timeout_s from agent_run where id = :run'),
                ids,
            )
            assert window.scalar_one() == 45
            await connection.execute(
                text(
                    """
                    insert into conversation_anchor
                        (id, conversation_id, external_message_id, kind,
                         agent_run_id, created_at)
                    values (:progress, :conversation, 'msg:2', 'run_progress',
                            :run, now())
                    """,
                ),
                ids,
            )

        # NOTE: v0.10.0 cannot hold a progress anchor, so only those go on the way down
        await _drive(engine, 'down', _V0_10)
        async with engine.connect() as connection:
            assert (await connection.execute(text(_V0_10_COUNTS))).one() == (
                1,
                1,
                1,
                1,
                1,
                1,
            )
            kinds = await connection.execute(
                text('select kind from conversation_anchor'),
            )
            assert kinds.scalars().all() == ['run_result']


def test_migration_history_has_a_single_head() -> None:
    scripts = ScriptDirectory.from_config(Config(toml_file='pyproject.toml'))
    heads = scripts.get_heads()
    bases = scripts.get_bases()
    revisions = list(scripts.walk_revisions())

    assert revisions, 'no revision found; the check would pass vacuously'
    # NOTE: two heads mean two branches were authored against the same parent and
    # `upgrade head` becomes ambiguous; alembic only reports it when you run it
    assert len(heads) == 1, f'divergent migration branches: {sorted(heads)}'
    assert len(bases) == 1, f'disconnected migration roots: {sorted(bases)}'


@_integration
async def test_identity_migration_refuses_unsafe_handles_before_schema_changes(
    database_url: str,
) -> None:
    from sqlalchemy.exc import DBAPIError

    async with _cloned_db(database_url, '5c2e8a1f7b34') as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    'INSERT INTO users (id, handle, display_name, created_at, updated_at) '
                    "VALUES (:id, '../unsafe', 'Fictional Person', now(), now())",
                ),
                {'id': UUID(int=91)},
            )
        with pytest.raises(DBAPIError, match='Invalid existing handles'):
            await _drive(engine, 'up', 'default@head')
        async with engine.connect() as connection:
            columns = (
                (
                    await connection.execute(
                        text(
                            'SELECT column_name FROM information_schema.columns '
                            "WHERE table_schema = 'public' AND table_name = 'users'",
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert 'memory_scope' not in columns


@_integration
async def test_event_log_downgrade_refuses_after_runtime_writes(
    database_url: str,
) -> None:
    from sqlalchemy.exc import DBAPIError

    async with _cloned_db(database_url, 'b8c9d0e1f208') as engine:
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        # NOTE: the backfill itself must not count as a runtime write
        await _drive(engine, 'down', 'b8c9d0e1f208')
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        async with engine.begin() as connection:
            await connection.execute(
                text('UPDATE conversation SET last_seq = last_seq'),
            )
            assert await connection.scalar(
                text('SELECT dirty FROM conversation_event_store_meta'),
            )
        with pytest.raises(DBAPIError, match='deliberately clear dirty'):
            await _drive(engine, 'down', 'b8c9d0e1f208')
        async with engine.begin() as connection:
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await _drive(engine, 'down', 'b8c9d0e1f208')


@_integration
async def test_v0_15_data_survives_the_document_table_and_its_removal(
    database_url: str,
) -> None:
    v0_15, person = 'd0e1f2a3b410', UUID(int=92)
    plain = RunOrigin(agent='a', actor='b', channel='c', chat='d', account=str(person))
    origin = plain.model_copy(
        update={
            'denied_tools': ('fetch',),
            'participants': (str(person),),
            'exclusive_bindings': (('muninn', 'user'),),
        },
    )
    count = text(
        'SELECT (SELECT count(*) FROM identity_account WHERE id = :id),'
        " (SELECT count(*) FROM message_push WHERE api_key = 'k')",
    )
    async with _cloned_db(database_url, v0_15) as engine:
        before = await _public_objects(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    'INSERT INTO identity_account (id, handle, display_name, created_at, updated_at) '
                    "VALUES (:id, 'person', 'Fictional Person', now(), now())",
                ),
                {'id': person},
            )
            await connection.execute(
                text(
                    'INSERT INTO message_push (id, api_key, idempotency_key,'
                    ' request_hash, status, updated_at) '
                    "VALUES (:id, 'k', 'i', 'h', 'pending', now())",
                ),
                {'id': person},
            )
        await _drive(engine, 'up', 'e1f2a3b4c511')
        # NOTE: only an added table, so v0.15 code still finds everything it knows
        added = await _public_objects(engine) - before
        assert {name for _, name in added} == {'config_document'}
        assert before <= await _public_objects(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    'INSERT INTO config_document (id, source, kind, path, scope,'
                    ' value, version, revision, updated_at) '
                    "VALUES (:id, 's', 'mcp', 'p', 'd', '{}', 'v', 1, now())",
                ),
                {'id': person},
            )
            await connection.execute(
                text(
                    'INSERT INTO agent_run (id, agent, runtime_kind, kind, workspace_key,'
                    ' prompt, timeout_s, created_by, created_at, updated_at, origin_scope)'
                    " VALUES (:id, 'a', 'runner', 'worker', 'w', 'p', 60, 'b', now(),"
                    ' now(), CAST(:origin AS jsonb))',
                ),
                {'id': person, 'origin': origin.model_dump_json()},
            )
            assert (await connection.execute(count, {'id': person})).one() == (1, 1)
        await _drive(engine, 'down', v0_15)
        assert await _public_objects(engine) == before
        async with engine.connect() as connection:
            assert (await connection.execute(count, {'id': person})).one() == (1, 1)
            stored = await connection.scalar(
                text('SELECT origin_scope FROM agent_run WHERE id = :id'),
                {'id': person},
            )
        # v0.15 refuses fields it does not know, and keeps every one it does.
        assert stored == plain.model_dump(mode='json')
        assert not {'denied_tools', 'participants', 'exclusive_bindings'} & set(stored)


@_integration
async def test_v0_17_data_survives_tasks_and_their_removal(database_url: str) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    chat, old, new, task = (UUID(int=n) for n in (171, 172, 173, 174))
    times = {'created_at': now, 'updated_at': now}
    schedule = {
        'chat_id': chat,
        'agent': 'a',
        'rrule': 'FREQ=DAILY',
        'time_zone': 'UTC',
        'prompt': 'p',
        'timeout_s': 60,
        'max_attempts': 1,
        'status': 'active',
        'next_run_at': now,
        **times,
    }
    card = {
        'chat_id': chat,
        'kind': 'options',
        'prompt': 'p',
        'status': 'pending',
        'expires_at': now + timedelta(days=1),
        **times,
    }
    run = {
        'agent': 'a',
        'runtime_kind': 'runner',
        'kind': 'k',
        'workspace_key': 'w',
        'prompt': 'p',
        'timeout_s': 60,
        'created_by': 'b',
        **times,
    }

    async def add(engine: AsyncEngine, rows: dict[str, dict[str, object]]) -> None:
        async with engine.begin() as connection:
            for name, row in rows.items():
                target = light_table(name, *(column(key) for key in row))
                await connection.execute(insert(target).values(row))

    async def stored(engine: AsyncEngine) -> dict[UUID, tuple[object, ...]]:
        query = text(
            'SELECT s.id, s.status, s.next_run_at, i.kind, i.status, r.status'
            ' FROM trigger_schedule s JOIN interaction i USING (id)'
            ' JOIN agent_run r USING (id)',
        )
        async with engine.connect() as connection:
            return {row[0]: tuple(row[1:]) for row in await connection.execute(query)}

    async with _cloned_db(database_url, 'e1f2a3b4c511') as engine:
        shape = await _public_objects(engine)
        await add(
            engine,
            {
                'chat': {'id': chat, 'channel': 'c', 'external_id': 'd', **times},
                'trigger_schedule': {'id': old, **schedule},
                'interaction': {'id': old, **card},
                'agent_run': {'id': old, **run},
            },
        )
        before = await stored(engine)
        assert before == {old: ('active', now, 'options', 'pending', 'queued')}
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        assert await stored(engine) == before
        await add(
            engine,
            {
                'task': {
                    'id': task,
                    'chat_id': chat,
                    'agent': 'a',
                    'title': 't',
                    'goal': 'g',
                    'done_when': 'd',
                    'status': 'active',
                    'completion': 'review',
                    'until_at': now + timedelta(days=1),
                    'created_by': 'agent:a',
                    **times,
                },
                'trigger_schedule': {'id': new, 'task_id': task, **schedule},
                'interaction': {
                    'id': new,
                    'task_id': task,
                    **card,
                    'kind': 'review',
                },
                'agent_run': {'id': new, 'task_id': task, **run},
            },
        )
        await _drive(engine, 'down', 'e1f2a3b4c511')
        assert await _public_objects(engine) == shape
        # NOTE: v0.17 must neither run a check without an end nor offer a dead card
        after = before | {new: ('cancelled', None, 'options', 'cancelled', 'queued')}
        assert await stored(engine) == after
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        assert await stored(engine) == after


@pytest.mark.integration
async def test_the_digest_choice_leaves_accounts_as_they_were(
    database_url: str,
) -> None:
    now, account = datetime.now(UTC), uuid4()
    columns = ('id', 'handle', 'display_name', 'created_at', 'updated_at')
    people = light_table('identity_account', *(column(key) for key in columns))
    async with _cloned_db(database_url, 'f2a3b4c5d612') as engine:
        shape = await _public_objects(engine)
        async with engine.begin() as connection:
            row = (account, 'person', 'Person', now, now)
            await connection.execute(
                insert(people).values(dict(zip(columns, row, strict=True))),
            )
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        async with engine.begin() as connection:
            chosen = light_table(
                'task_digest',
                *(column(key) for key in ('account_id', 'at', 'updated_at')),
            )
            await connection.execute(
                insert(chosen).values(account_id=account, at='08:00', updated_at=now),
            )
        await _drive(engine, 'down', 'f2a3b4c5d612')
        assert await _public_objects(engine) == shape
        async with engine.connect() as connection:
            assert (await connection.scalars(people.select())).all() == [account]


@pytest.mark.integration
async def test_claims_are_numbered_on_the_runs_v0_18_left(database_url: str) -> None:
    now, chat = datetime(2026, 1, 1, tzinfo=UTC), UUID(int=180)
    times = {'created_at': now, 'updated_at': now}
    left = {
        'queued': ('queued', 0, None),
        'running': ('running', 1, None),
        'stopping': ('cancelled', 1, None),
        'finished': ('succeeded', 1, now),
    }
    ids = {name: UUID(int=181 + n) for n, name in enumerate(left)}
    columns = (
        'id',
        'chat_id',
        'agent',
        'runtime_kind',
        'kind',
        'workspace_key',
        'prompt',
        'timeout_s',
        'created_by',
        'status',
        'attempt_count',
        'finished_at',
        *times,
    )
    run = light_table('agent_run', *(column(key) for key in columns))
    rest = chat, 'a', 'api', 'turn', 'w', 'p', 60, 'schedule:a'

    async def rows(engine: AsyncEngine, *more: str) -> dict[str, tuple[object, ...]]:
        names = 'id', 'status', 'attempt_count', 'finished_at', *more
        source = light_table('agent_run', *(column(name) for name in names))
        async with engine.connect() as connection:
            found = {
                row[0]: tuple(row[1:])
                for row in await connection.execute(source.select())
            }
        return {name: found[id] for name, id in ids.items()}

    async def claims(engine: AsyncEngine, name: str) -> None:
        """Take the run as v0.18 does, which knows nothing of the number."""
        async with engine.begin() as connection:
            await connection.execute(
                run.update()
                .where(run.c.id == ids[name])
                .values(status='running', attempt_count=run.c.attempt_count + 1),
            )

    async with _cloned_db(database_url, 'a3b4c5d6e713') as engine:
        shape = await _public_objects(engine)
        async with engine.begin() as connection:
            target = light_table(
                'chat',
                *(column(key) for key in ('id', 'channel', 'external_id', *times)),
            )
            await connection.execute(
                insert(target).values(id=chat, channel='c', external_id='d', **times),
            )
            for name, state in left.items():
                values = ids[name], *rest, *state, now, now
                await connection.execute(
                    insert(run).values(dict(zip(columns, values, strict=True))),
                )
        await _drive(engine, 'up', 'b4c5d6e7f814')
        assert await rows(engine) == left
        numbers = await rows(engine, 'claim', 'parent_claim')
        assert {row[3:] for row in numbers.values()} == {(1, None)}

        await claims(engine, 'queued')
        await claims(engine, 'running')
        async with engine.begin() as connection:
            # NOTE: a renewal, a cancellation and an ending leave the number alone
            await connection.execute(run.update().values(updated_at=now))
            for changed in ({'status': 'cancelled'}, {'finished_at': now}):
                await connection.execute(
                    run.update().where(run.c.id == ids['running']).values(changed),
                )
        numbers = await rows(engine, 'claim')
        assert {name: row[3] for name, row in numbers.items()} == {
            'queued': 2,
            'running': 2,
            'stopping': 1,
            'finished': 1,
        }

        await _drive(engine, 'down', 'a3b4c5d6e713')
        assert await _public_objects(engine) == shape
        await claims(engine, 'queued')
        assert (await rows(engine))['queued'] == ('running', 2, None)
        await _drive(engine, 'up', 'b4c5d6e7f814')
        assert (await rows(engine, 'claim'))['queued'][3] == 1


@_integration
async def test_turn_queue_downgrade_requires_a_drained_queue(database_url: str) -> None:
    async with _cloned_db(database_url, 'b4c5d6e7f814') as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                insert into agent_run
                    (id, agent, runtime_kind, kind, workspace_key, prompt, timeout_s,
                     created_by, status, created_at, updated_at)
                values (gen_random_uuid(), 'a', 'api', 'turn', 'w', 'p', 60,
                        'schedule:a', 'cancelled', now(), now())
                """),
            )
        await _drive(engine, 'up', _LAST_REVERSIBLE)
        async with engine.connect() as connection:
            assert (
                await connection.scalar(text('select topic_key from agent_run')) is None
            )
        with pytest.raises(RuntimeError, match='unfinished'):
            await _drive(engine, 'down', 'b4c5d6e7f814')
        async with engine.begin() as connection:
            assert await connection.scalar(text('select count(*) from turn_input')) == 0
            await connection.execute(text('update agent_run set finished_at = now()'))
        await _drive(engine, 'down', 'b4c5d6e7f814')


@_integration
@pytest.mark.parametrize('state', ['queued', 'running', 'cancelled', 'pending'])
async def test_downgrade_waits_for_jobs_and_http_outcomes(
    database_url: str,
    state: str,
) -> None:
    async with _cloned_db(database_url, _LAST_REVERSIBLE) as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                insert into agent_run
                    (id, agent, runtime_kind, kind, workspace_key, prompt, timeout_s,
                     created_by, status, created_at, updated_at)
                values (gen_random_uuid(), 'a', 'api', 'job', 'w', 'p', 60,
                        'job:a', :status, now(), now())
                """),
                {'status': 'queued' if state == 'pending' else state},
            )
            if state == 'pending':
                await connection.execute(
                    text("""
                    update agent_run set kind = 'turn', created_by = 'http:test',
                        status = 'succeeded', topic_key = 'chat', finished_at = now(),
                        output = jsonb_build_object('http_pending',
                            jsonb_build_object('status', 'succeeded'))
                    """),
                )
        with pytest.raises(RuntimeError, match='unfinished'):
            await _drive(engine, 'down', 'b4c5d6e7f814')
        async with engine.begin() as connection:
            assert await connection.scalar(text('select count(*) from turn_input')) == 0
            await connection.execute(
                text(
                    'update agent_run set finished_at = now(), '
                    "status = 'succeeded', output = null",
                ),
            )
        await _drive(engine, 'down', 'b4c5d6e7f814')


@_integration
async def test_v019_http_options_survive_upgrade_and_rollback(
    database_url: str,
) -> None:
    previous = 'a3b4c5d6e713'
    async with _cloned_db(database_url, previous) as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                insert into agent_run
                    (id, agent, runtime_kind, kind, workspace_key, prompt, timeout_s,
                     created_by, status, created_at, updated_at, finished_at, payload)
                values (gen_random_uuid(), 'a', 'api', 'turn', 'w', 'p', 60,
                        'http:test', 'succeeded', now(), now(), now(),
                        jsonb_build_object('model', 'gateway/example', 'effort', 'none'))
                """),
            )
        for direction, revision in (('up', _LAST_REVERSIBLE), ('down', previous)):
            await _drive(engine, direction, revision)
            async with engine.connect() as connection:
                row = await connection.execute(
                    text('select status, payload from agent_run'),
                )
                assert row.one() == (
                    'succeeded',
                    {'model': 'gateway/example', 'effort': 'none'},
                )


@_integration
async def test_existing_http_group_keeps_the_key_default(database_url: str) -> None:
    previous = 'd6e7f8091a16'
    group = uuid4()
    async with _cloned_db(database_url, previous) as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                with created as (
                    insert into chat (id, channel, external_id, created_at, updated_at)
                    values (gen_random_uuid(), :channel, :external, now(), now())
                    returning id
                )
                insert into conversation (id, chat_id) select :group_id, id from created
                """),
                {
                    'channel': f'http:group:{group}',
                    'external': str(group),
                    'group_id': group,
                },
            )
            await connection.execute(
                text("""
                insert into http_group_member (id, conversation_id, member, owner)
                values (gen_random_uuid(), :group_id, 'owner', true)
                """),
                {'group_id': group},
            )
        await _drive(engine, 'up', 'e7f8091a2b17')
        async with engine.connect() as connection:
            row = await connection.execute(
                text("""
                select c.group_agents, m.owner from conversation c
                join http_group_member m on m.conversation_id = c.id
                where c.id = :group_id
                """),
                {'group_id': group},
            )
            assert row.one() == (None, True)


@_integration
async def test_decision_trigger_preserves_existing_rooms(database_url: str) -> None:
    async with _cloned_db(database_url, 'f8091a2b3c18') as engine:
        room = uuid4()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    'INSERT INTO telegram_room (id, chat, primary_channel, active, verified, verify_after, last_event) '
                    "VALUES (:id, '42', 'support', '{support}', '{}', '{}', '{}')",
                ),
                {'id': room},
            )
        await _drive(engine, 'up', '091a2b3c4d19')
        async with engine.connect() as connection:
            assert await connection.scalar(text('SELECT id FROM telegram_room')) == room
            assert (
                await connection.scalar(text('SELECT count(*) FROM trigger_decision'))
                == 0
            )


@_integration
async def test_legacy_cleanup_is_irreversible(database_url: str) -> None:
    async with _cloned_db(database_url, _LAST_REVERSIBLE) as engine:
        await _drive(engine, 'up', 'head')
        tables = await _public_tables(engine)
        assert not any(name.startswith('legacy_') for name in tables)
        assert 'conversation_event_store_meta' not in tables
        assert not any(
            kind == 'routine' and name.startswith('conversation_event_store_')
            for kind, name in await _public_objects(engine)
        )
        with pytest.raises(RuntimeError, match=r'restore.*backup'):
            await _drive(engine, 'down', _LAST_REVERSIBLE)


@_integration
async def test_pushes_survive_the_dropped_marker(database_url: str) -> None:
    async with _cloned_db(database_url, '5e6f7a8b9c24') as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text("""
                insert into message_push
                    (id, api_key, idempotency_key, request_hash, status, updated_at,
                     outbox_migration)
                values (gen_random_uuid(), 'ops', 'k', 'h', 'pending', now(), 'd0e1f2a3b410')
                """),
            )
        await _drive(engine, 'up', '6f7a8b9c0d25')
        async with engine.connect() as connection:
            row = (await connection.execute(text('select * from message_push'))).one()
        assert 'outbox_migration' not in row._mapping
        assert (row.api_key, row.idempotency_key, row.status) == ('ops', 'k', 'pending')

        await _drive(engine, 'down', '5e6f7a8b9c24')
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    text('select outbox_migration from message_push'),
                )
                is None
            )
