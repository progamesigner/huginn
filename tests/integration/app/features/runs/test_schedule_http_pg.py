from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.core.config.registry import HuginnConfig
from app.core.targets import TargetRequest
from app.features.messages.exceptions import ForbiddenAgentError
from app.features.runs.exceptions import (
    ForbiddenExecutorError,
    ForbiddenRunsError,
    RunNotFoundError,
)
from app.features.runs.repositories.schedules import schedule_thread
from app.features.runs.schedule_http import ScheduleHTTP
from app.features.runs.schedule_schemas import CreateSchedule, PatchSchedule
from app.features.runs.schedules import ScheduleService
from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


def service(session: AsyncSession) -> ScheduleHTTP:
    mapped_tables()

    @asynccontextmanager
    async def reading() -> AsyncGenerator[AsyncSession]:
        yield session

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        async with session.begin_nested():
            yield session

    database = MagicMock()
    database.session, database.transaction = reading, transaction
    clock, guid = FakeClock(), GUIDManager()
    config = HuginnConfig(sections={})
    return ScheduleHTTP(
        database,
        guid,
        clock,
        config,
        ScheduleService(database, guid, clock, config),
        MagicMock(),
    )


def client() -> ApiClient:
    return ApiClient(
        key='schedule-' + uuid4().hex,
        agents=frozenset({'scout'}),
        run_executors=frozenset(),
    )


def body() -> CreateSchedule:
    return CreateSchedule(
        target=TargetRequest(channel='http', chat=uuid4().hex),
        agent='scout',
        prompt='Scheduled',
        timezone='UTC',
        rrule='FREQ=DAILY;BYHOUR=9',
    )


async def test_schedule_crud_and_page_cursors_are_scoped(session: AsyncSession) -> None:
    http, caller = service(session), client()
    first = await http.create(body(), caller)
    second = await http.create(body(), caller)
    page = await http.listing(caller, None, None, None, None, 1)
    assert len(page.data) == 1
    assert page.next_cursor is not None
    tail = await http.listing(caller, None, None, None, page.next_cursor, 1)
    assert {page.data[0].id, tail.data[0].id} == {first.id, second.id}
    assert tail.next_cursor is None
    assert 'origin_scope' not in first.model_dump()
    assert not (await http.listing(client(), None, None, None, None, 20)).data
    for identifier in (first.id, second.id):
        with pytest.raises(RunNotFoundError):
            await http.patch(identifier, PatchSchedule(prompt='stolen'), client())
        with pytest.raises(RunNotFoundError):
            await http.delete(identifier, client())
    row = await session.get(TriggerScheduleRecord, first.id)
    assert row is not None
    row.status, row.run_count, row.next_run_at = 'paused', 17, None
    await session.flush()
    changed = await http.patch(first.id, PatchSchedule(prompt='changed'), caller)
    assert changed.prompt == 'changed'
    assert row.status == 'paused'
    assert row.run_count == 17
    assert row.next_run_at is None
    await http.delete(first.id, caller)
    assert await session.get(TriggerScheduleRecord, first.id) is None


async def test_http_pause_edit_and_resume_preserve_the_schedule(
    session: AsyncSession,
) -> None:
    http, caller = service(session), client()
    job = await http.create(body(), caller)
    assert job.status == 'active'
    assert job.next_run_at is not None
    paused = await http.patch(job.id, PatchSchedule(status='paused'), caller)
    assert (paused.status, paused.next_run_at) == ('paused', None)
    edited = await http.patch(job.id, PatchSchedule(prompt='Changed'), caller)
    assert (edited.status, edited.next_run_at) == ('paused', None)
    with pytest.raises(RunNotFoundError):
        await http.patch(job.id, PatchSchedule(status='active'), client())
    resumed = await http.patch(job.id, PatchSchedule(status='active'), caller)
    assert resumed.prompt == 'Changed'
    assert (resumed.status, resumed.next_run_at) == ('active', job.next_run_at)


async def test_schedule_permission_agent_and_executor_checks(
    session: AsyncSession,
) -> None:
    http, caller = service(session), client()
    with pytest.raises(ForbiddenRunsError):
        await http.create(body(), replace(caller, run_executors=None))
    with pytest.raises(ForbiddenAgentError):
        await http.create(body(), replace(caller, agents=frozenset()))
    with pytest.raises(ForbiddenAgentError):
        await http.listing(caller, None, None, 'admin', None, 20)
    with pytest.raises(ForbiddenExecutorError):
        await http.create(body().model_copy(update={'executor': 'box/codex'}), caller)
    saved = await http.create(body(), caller)
    with pytest.raises(ForbiddenAgentError):
        await http.patch(saved.id, PatchSchedule(agent='admin'), caller)
    with pytest.raises(RunNotFoundError):
        await http.patch(
            saved.id,
            PatchSchedule(prompt='hidden'),
            replace(caller, agents=frozenset()),
        )
    with pytest.raises(RunNotFoundError):
        await http.delete(saved.id, replace(caller, agents=frozenset()))
    row = await session.get(TriggerScheduleRecord, saved.id)
    assert row is not None
    row.executor = 'box/codex'
    await session.flush()
    assert not (await http.listing(caller, None, None, None, None, 20)).data
    with pytest.raises(RunNotFoundError):
        await http.patch(saved.id, PatchSchedule(prompt='denied'), caller)
    with pytest.raises(RunNotFoundError):
        await http.delete(saved.id, caller)


async def test_one_time_schedule_rounds_and_preserves_due_on_partial_patches(
    session: AsyncSession,
) -> None:
    http, caller = service(session), client()
    saved = await http.create(
        CreateSchedule(
            target=body().target,
            agent='scout',
            prompt='once',
            timezone='Asia/Taipei',
            at=datetime(2030, 1, 1, 8, 0, 59, tzinfo=UTC),
        ),
        caller,
    )
    assert saved.next_run_at == datetime(2030, 1, 1, 8, 0, tzinfo=UTC)
    patched = await http.patch(saved.id, PatchSchedule(prompt='updated'), caller)
    assert patched.next_run_at == saved.next_run_at

    changed = await http.patch(saved.id, PatchSchedule(timezone='UTC'), caller)
    assert changed.next_run_at == saved.next_run_at
    row = await session.get(TriggerScheduleRecord, saved.id)
    assert row is not None
    assert row.dtstart_at == saved.next_run_at


@pytest.mark.parametrize(
    'changes',
    [
        {'at': '2031-01-01T08:00:00Z'},
        {'rrule': 'FREQ=DAILY;BYHOUR=10'},
        {'cron': '0 10 * * *'},
    ],
)
async def test_completed_schedule_rescheduling_reactivates_and_resets_count(
    session: AsyncSession,
    changes: dict[str, str],
) -> None:
    http, caller = service(session), client()
    saved = await http.create(body(), caller)
    row = await session.get(TriggerScheduleRecord, saved.id)
    assert row is not None
    row.status, row.run_count, row.next_run_at = 'completed', 1, None
    await session.flush()
    patched = await http.patch(saved.id, PatchSchedule.model_validate(changes), caller)
    await session.refresh(row)
    assert row.status == 'active'
    assert row.run_count == 0
    assert row.next_run_at == patched.next_run_at
    assert row.next_run_at is not None
    assert row.next_run_at > http.clock.now()


async def test_external_schedule_listing_needs_an_explicit_chat(
    session: AsyncSession,
) -> None:
    from app.core.exceptions import InvalidRequestError
    from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList

    http, caller = service(session), client()
    http.config = HuginnConfig(
        sections={
            CHANNELS.key: ChannelConfigList(
                root={'telegram_main': ChannelConfig(kind='telegram')},
            ),
        },
    )
    first_body = body().model_copy(
        update={
            'target': TargetRequest(channel='telegram_main', chat=uuid4().hex),
        },
    )
    first = await http.create(first_body, caller)
    await http.create(
        body().model_copy(
            update={
                'target': TargetRequest(channel='telegram_main', chat=uuid4().hex),
            },
        ),
        caller,
    )
    with pytest.raises(InvalidRequestError, match='External target requires chat'):
        await http.listing(caller, 'telegram_main', None, None, None, 20)
    assert first_body.target is not None
    page = await http.listing(
        caller,
        'telegram_main',
        first_body.target.chat,
        None,
        None,
        20,
    )
    assert [item.id for item in page.data] == [first.id]


async def test_runner_schedule_defaults_to_prompt_and_keeps_explicit_kind(
    session: AsyncSession,
) -> None:
    from app.features.runs.config import RUNNERS, RunnerConfigList

    http, caller = service(session), client()
    config = HuginnConfig(
        sections={
            RUNNERS.key: RunnerConfigList.model_validate(
                {'box': {'token': 'runner-test-token'}},
            ),
        },
    )
    http.config = config
    http.schedules = ScheduleService(http.database, http.guid, http.clock, config)
    caller = replace(caller, run_executors=frozenset({'box/codex/main'}))
    values = body().model_dump(exclude={'kind'})
    values['executor'] = 'box/codex/main'
    saved = await http.create(CreateSchedule.model_validate(values), caller)
    assert saved.kind == 'prompt'
    assert saved.executor == 'box/codex/main'
    values['kind'] = 'review'
    explicit = await http.create(CreateSchedule.model_validate(values), caller)
    assert explicit.kind == 'review'


async def test_timezone_patch_preserves_recurring_schedule_anchor(
    session: AsyncSession,
) -> None:
    http, caller = service(session), client()
    saved = await http.create(body(), caller)
    row = await session.get(TriggerScheduleRecord, saved.id)
    assert row is not None
    anchor = datetime(2030, 1, 1, 8, tzinfo=UTC)
    row.dtstart_at = anchor
    row.next_run_at = datetime(2030, 1, 1, 9, tzinfo=UTC)
    await session.flush()
    changed = await http.patch(saved.id, PatchSchedule(timezone='Asia/Taipei'), caller)
    await session.refresh(row)
    assert row.dtstart_at == anchor
    assert changed.next_run_at == datetime(2030, 1, 2, 1, tzinfo=UTC)


async def test_a_patch_leaves_a_schedule_in_its_topic_unless_it_changes_chats(
    session: AsyncSession,
) -> None:
    http, caller = service(session), client()
    made = await http.create(body(), caller)
    row = await session.get(TriggerScheduleRecord, made.id)
    assert row is not None
    assert isinstance(row.origin_scope, dict)
    row.origin_scope = {**row.origin_scope, 'thread_key': '9'}
    await session.flush()

    await http.patch(made.id, PatchSchedule(prompt='changed'), caller)
    await session.refresh(row)
    assert schedule_thread(row.origin_scope) == '9'

    elsewhere = TargetRequest(channel='http', chat=uuid4().hex)
    await http.patch(made.id, PatchSchedule(target=elsewhere), caller)
    await session.refresh(row)
    assert schedule_thread(row.origin_scope) == ''
