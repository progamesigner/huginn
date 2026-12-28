"""Whose documents configure a schedule is decided by who owns the library now."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import override
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import select

from app.contracts.runs import LocalRunsContract
from app.features.agents.entities import TurnScope
from app.features.agents.services import _turn_scope
from app.features.assets.config import AssetsConfig
from app.features.assets.entities import ConfigAbsent, ConfigValid
from app.features.assets.services import AssetsService
from app.features.identities.entities import User
from app.features.identities.repositories import IdentityRepository
from app.features.identities.services import PrincipalResolver
from app.features.runs.background import TurnWorker
from app.features.runs.schedules import ScheduleService
from app.features.runs.services import Signals
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from app.features.tools.schedules.runner import ScheduledTurnRunner
from app.features.tools.schedules.tool import SchedulesTool, SchedulesToolConfig
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.temporal import ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.integration.app.features.runs.test_run_queue_pg import (
    _config,
    _FixedClock,
    _RecordingTurns,
)
from tests.unit.app.features.mcp.test_bridge import FakeClient

pytestmark = pytest.mark.integration


class Vault(FakeClient):
    notes: dict[str, str]

    def __init__(self) -> None:
        super().__init__()
        self.notes = {}

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        return self.notes[str(arguments['user'])]


def _assets(client: Vault) -> AssetsService:
    config = AssetsConfig.model_validate(
        {
            'sources': {
                'one': {
                    'kind': 'mcp',
                    'server': 's',
                    'read_tool': 'cat',
                    'bind': {'user': 'binding.team.library'},
                    'scope_key': 'user',
                    'documents': {'hooks': 'hooks.json'},
                },
            },
        },
    )
    return AssetsService(config, client, FakeClock(), logger=make_logger())


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize('change', ['nothing', 'shared', 'moved', 'gone'])
async def test_a_schedule_reads_documents_as_its_owner_stands_now(
    database_url: str,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NOTE: without the random step, the number counts the claims
    monkeypatch.setattr('app.features.runs.repositories.background._STEP', 1)
    database = DatabaseManager({None: database_url})
    guid, clock = GUIDManager(), ClockManager()
    first, second = f'lib-{uuid4().hex}', f'lib-{uuid4().hex}'

    async def bind(account: UUID, library: str, *, exclusive: bool = True) -> None:
        async with database.transaction() as session:
            await IdentityRepository(session, guid, clock).set_binding(
                account,
                'team',
                'library',
                library,
                is_exclusive=exclusive,
            )

    async def person(name: str) -> User:
        async with database.transaction() as session:
            return await IdentityRepository(session, guid, clock).create_user(
                f'{name}-{uuid4().hex[:12]}',
                name,
            )

    alice, bob = await person('alice'), await person('bob')
    await bind(alice.id, first)
    resolver = PrincipalResolver(database, guid, clock)
    turns = _RecordingTurns()
    runner = ScheduledTurnRunner(
        _config,
        lambda: turns,
        identities=lambda: resolver,
        runs=lambda: MagicMock(spec=LocalRunsContract),
    )
    now = _FixedClock(datetime(2026, 12, 9, 0, 59, tzinfo=UTC))
    service = ScheduleService(
        database,
        guid,
        now,
        _config(),
        turns=lambda: runner,
        logger=MagicMock(),
    )
    before = await resolver.find_by_id(alice.id)
    assert before is not None
    chat = uuid4().hex
    created = TurnScope(
        actor=f'user:{alice.id}',
        agent='scout',
        channel='primary',
        chat=chat,
        account=str(uuid4()) if change == 'gone' else str(alice.id),
        handle=alice.handle,
        bindings=before.bindings,
        exclusive_bindings=before.exclusive_bindings,
    )
    tool = SchedulesTool(
        service,
        SchedulesToolConfig(kind='schedules', executors=()),
        created,
    )
    await tool.invoke(
        json.dumps(
            {
                'action': 'create',
                'cron': '0 9 * * *',
                'timezone': 'Asia/Taipei',
                'prompt': 'Briefing',
            },
        ),
    )

    vault = Vault()
    vault.notes[first] = '{"deny": ["send"]}'
    if change == 'shared':
        await bind(alice.id, first, exclusive=False)
        await bind(bob.id, first, exclusive=False)
        vault.notes[first] = '{"owner": "bob"}'
    elif change == 'moved':
        await bind(alice.id, second)
        await bind(bob.id, first)
        vault.notes[first] = '{"owner": "bob"}'
        vault.notes[second] = '{"deny": ["send"]}'

    now.current += timedelta(minutes=2)
    await service.dispatch()
    from app.providers.contributions import _schedules

    container = MagicMock()
    container.resolve.return_value = runner
    worker = TurnWorker(
        [_schedules(container)],
        lambda: database,
        MagicMock(),
        lambda: None,
        Signals(),
        guid,
        now,
        MagicMock(),
    )
    # A creator who cannot be read is looked up again until the tries run out.
    for _ in range(3):
        await worker.process()
        now.current += timedelta(minutes=2)
    async with database.session() as session:
        status = await session.scalar(
            select(AgentRunRecord.status).where(
                AgentRunRecord.origin_scope['chat'].as_string() == chat,
            ),
        )
    assert status == ('failed' if change == 'gone' else 'succeeded')

    mine = [r for r in turns.requests if r.chat == chat]
    await database.dispose()
    if change == 'gone':
        assert not mine
        return
    (request,) = mine
    assert request.claim is not None
    # NOTE: a new run has 1, so its first worker holds 2
    assert request.claim.number == 2
    scope = _turn_scope(request, 'scout', logger=MagicMock())
    found = await _assets(vault).read_config('one', 'hooks', scope)
    assert scope.account == str(alice.id)
    if change == 'shared':
        assert found == ConfigAbsent()
    else:
        assert isinstance(found, ConfigValid)
        assert set(found.value) == {'deny'}
