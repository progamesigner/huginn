import asyncio
from collections.abc import Callable
from typing import override
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from typer.testing import CliRunner, Result

from app.core.application import App
from app.core.providers.command import CommandProvider
from app.features.identities.commands import cli
from app.features.identities.contracts import IdentityTargetServiceContract
from app.features.identities.sources.sqlalchemy import (
    IdentityAuditEventRecord,
    IdentityBindingRecord,
)
from app.features.identities.tokens import IdentityTokenCodec
from lib.command import CommandContract
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDContract, GUIDManager
from lib.temporal import ClockContract, ClockManager

pytestmark = pytest.mark.integration

type Invoke = Callable[..., Result]


class _Database(ProviderContract):
    def __init__(self, url: str) -> None:
        self.url = url

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            DatabaseContract,
            factory=lambda _: DatabaseManager({None: self.url}),
        )
        container.bind(GUIDContract, instance=GUIDManager())
        container.bind(ClockContract, instance=ClockManager())
        targets = MagicMock(spec=IdentityTargetServiceContract)
        targets.resolve.return_value = ('http', 'portal')
        container.bind(IdentityTargetServiceContract, instance=targets)
        container.bind(IdentityTokenCodec, instance=IdentityTokenCodec(b'r' * 32))


@pytest.fixture
def run(_migrated: None, database_url: str) -> Invoke:
    container = App().build(CommandProvider(), _Database(database_url))
    commands = container.resolve(CommandContract)
    commands.mount('identities', cli)
    runner = CliRunner()

    def invoke(*arguments: str) -> Result:
        return runner.invoke(commands.app, ['identities', *arguments])

    return invoke


def _rows(database_url: str, service: str) -> list[tuple[str, str, bool, str]]:
    async def read() -> list[tuple[str, str, bool, str]]:
        database = DatabaseManager({None: database_url})
        async with database.session() as session:
            rows = await session.execute(
                select(
                    IdentityBindingRecord.scope_key,
                    IdentityBindingRecord.scope_value,
                    IdentityBindingRecord.is_exclusive,
                    IdentityBindingRecord.approved_by,
                ).where(IdentityBindingRecord.service == service),
            )
            return [tuple(row) for row in rows.tuples()]

    return asyncio.run(read())


def _audits(database_url: str, service: str) -> list[tuple[str, object]]:
    async def read() -> list[tuple[str, object]]:
        database = DatabaseManager({None: database_url})
        async with database.session() as session:
            rows = await session.execute(
                select(IdentityAuditEventRecord)
                .where(IdentityAuditEventRecord.realm == service)
                .order_by(IdentityAuditEventRecord.occurred_at),
            )
            return [(row.event_type, row.metadata_) for row in rows.scalars()]

    return asyncio.run(read())


def test_bindings_can_be_set_listed_and_removed_with_audit(
    run: Invoke,
    database_url: str,
) -> None:
    tag = uuid4().hex[:8]
    alice, bob, service = f'alice-{tag}', f'bob-{tag}', f'gna-{tag}'
    assert run('user', 'create', alice, 'Alice').exit_code == 0
    assert run('user', 'create', bob, 'Bob').exit_code == 0

    bound = run(
        'binding',
        'set',
        alice,
        service,
        'identity',
        'a-1',
        '--approved-by',
        'op',
    )
    assert bound.exit_code == 0, bound.output
    assert f'Bound {alice} {service}.identity=a-1 (exclusive).' in bound.output

    # NOTE: exclusive values belong to one user, shared ones may repeat
    taken = run(
        'binding',
        'set',
        bob,
        service,
        'identity',
        'a-1',
        '--approved-by',
        'op',
    )
    assert taken.exit_code == 1
    assert 'already holds' in taken.stderr
    shared = run(
        'binding',
        'set',
        bob,
        service,
        'identity',
        'a-1',
        '--shared',
        '--approved-by',
        'op',
    )
    assert shared.exit_code == 1
    assert (
        run(
            'binding',
            'set',
            bob,
            service,
            'team',
            'blue',
            '--shared',
            '--approved-by',
            'op',
        ).exit_code
        == 0
    )
    assert (
        run(
            'binding',
            'set',
            alice,
            service,
            'team',
            'blue',
            '--shared',
            '--approved-by',
            'op',
        ).exit_code
        == 0
    )
    assert (
        run(
            'binding',
            'set',
            alice,
            service,
            'team',
            'blue',
            '--approved-by',
            'op',
        ).exit_code
        == 1
    )

    moved = run(
        'binding',
        'set',
        alice,
        service,
        'identity',
        'a-2',
        '--approved-by',
        'lead',
    )
    assert moved.exit_code == 0, moved.output
    assert sorted(_rows(database_url, service)) == [
        ('identity', 'a-2', True, 'lead'),
        ('team', 'blue', False, 'op'),
        ('team', 'blue', False, 'op'),
    ]

    listed = run('binding', 'list', '--service', service)
    assert listed.exit_code == 0
    assert listed.output.splitlines() == [
        f'{alice} {service}.identity=a-2 exclusive approved_by=lead',
        f'{alice} {service}.team=blue shared approved_by=op',
        f'{bob} {service}.team=blue shared approved_by=op',
    ]
    assert run('binding', 'list', '--user', bob, '--service', service).output == (
        f'{bob} {service}.team=blue shared approved_by=op\n'
    )

    removed = run('binding', 'remove', alice, service, 'identity', '--removed-by', 'op')
    assert removed.exit_code == 0, removed.output
    assert 'was a-2' in removed.output
    missing = run('binding', 'remove', alice, service, 'identity', '--removed-by', 'op')
    assert missing.exit_code == 1

    audits = _audits(database_url, service)
    assert [event for event, _ in audits] == [
        'binding_set',
        'binding_set',
        'binding_set',
        'binding_set',
        'binding_removed',
    ]
    assert audits[3][1] == {
        'scope_key': 'identity',
        'scope_value': 'a-2',
        'previous_value': 'a-1',
        'is_exclusive': True,
        'approved_by': 'lead',
    }
    assert audits[4][1] == {
        'scope_key': 'identity',
        'previous_value': 'a-2',
        'removed_by': 'op',
    }


@pytest.mark.parametrize(
    ('service', 'key', 'value', 'error'),
    [
        ('GNA', 'identity', 'a-1', 'service must be'),
        ('gna', 'Identity', 'a-1', 'key must be'),
        ('gna', 'identity', 'a b', 'value must be'),
        ('gna', 'identity', 'x' * 257, 'value must be'),
        ('muninn', 'user', 'a:b', 'invalid memory scope'),
    ],
)
def test_invalid_bindings_are_refused_without_writing(
    run: Invoke,
    service: str,
    key: str,
    value: str,
    error: str,
) -> None:
    handle = f'carol-{uuid4().hex[:8]}'
    assert run('user', 'create', handle, 'Carol').exit_code == 0
    result = run('binding', 'set', handle, service, key, value, '--approved-by', 'op')
    assert result.exit_code == 1
    assert error in result.stderr


def test_memory_scope_cannot_take_another_users_handle(run: Invoke) -> None:
    tag = uuid4().hex[:8]
    dave, erin = f'dave-{tag}', f'erin-{tag}'
    assert run('user', 'create', dave, 'Dave').exit_code == 0
    assert run('user', 'create', erin, 'Erin').exit_code == 0
    result = run('binding', 'set', dave, 'muninn', 'user', erin, '--approved-by', 'op')
    assert result.exit_code == 1
    assert 'handle of another user' in result.stderr
    assert (
        run(
            'binding',
            'set',
            dave,
            'muninn',
            'user',
            dave,
            '--approved-by',
            'op',
        ).exit_code
        == 0
    )


def test_unknown_user_is_refused(run: Invoke) -> None:
    result = run(
        'binding',
        'set',
        'nobody-x',
        'gna',
        'identity',
        'a',
        '--approved-by',
        'op',
    )
    assert result.exit_code == 1
    assert 'was not found' in result.stderr


def test_memory_scope_reserved_by_registration_cannot_be_bound(run: Invoke) -> None:
    handle, scope = uuid4().hex, uuid4().hex
    assert run('user', 'create', handle, 'Alice').exit_code == 0
    invite = run('registration-invite', 'http:portal', 'op', '--existing-scope', scope)
    assert invite.exit_code == 0
    bind = ('binding', 'set', handle, 'muninn', 'user', scope, '--approved-by', 'op')
    result = run(*bind)
    assert result.exit_code == 1
    assert 'reserved by an invitation' in result.stderr
    assert f'muninn.user={handle}' in run('binding', 'list', '--user', handle).stdout

    invite_id = invite.stdout.splitlines()[0].removeprefix('Invite ID: ')
    assert run('revoke', invite_id).exit_code == 0
    assert run(*bind).exit_code == 0
