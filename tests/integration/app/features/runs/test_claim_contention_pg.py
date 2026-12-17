import asyncio
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.contracts.runs import RunOrigin
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
)
from app.features.runs.entities import Run, RunSpec
from app.features.runs.repositories import RunRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture(scope='module', autouse=True)
def _model_registry() -> None:
    mapped_tables()


async def _queued_pair(engine: AsyncEngine, runner: str) -> tuple[Run, Run]:
    guid, clock = GUIDManager(), FakeClock()
    runs = []
    async with AsyncSession(engine) as session, session.begin():
        for priority in (10, 0):
            chat = uuid4().hex
            run, _ = await RunRepository(session, guid).create(
                RunSpec(
                    kind='turn',
                    executors=(f'{runner}/codex/main',),
                    payload={},
                    priority=priority,
                    origin=('claim-contention', chat),
                    origin_scope=RunOrigin(
                        agent='scout',
                        actor='test',
                        channel='claim-contention',
                        chat=chat,
                    ),
                ),
                'test',
                None,
                clock.now(),
            )
            runs.append(run)
    return runs[0], runs[1]


async def _claim(session: AsyncSession, runner: str) -> UUID:
    await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
    claimed = await asyncio.wait_for(
        RunRepository(session, GUIDManager()).claim(
            runner,
            (f'{runner}/codex/main',),
            FakeClock().now(),
            timedelta(seconds=30),
        ),
        5,
    )
    assert claimed is not None
    return claimed.run.id


async def _cleanup(engine: AsyncEngine, pair: tuple[Run, Run]) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            delete(ConversationRecord).where(
                ConversationRecord.id.in_([run.chat_id for run in pair]),
            ),
        )


async def test_claim_skips_a_locked_higher_priority_run(database_url: str) -> None:
    engine = create_async_engine(database_url)
    runner = uuid4().hex
    pair = await _queued_pair(engine, runner)
    first, second = pair
    try:
        async with AsyncSession(engine) as holder, holder.begin():
            await holder.scalar(
                select(AgentRunRecord)
                .where(AgentRunRecord.id == first.id)
                .with_for_update(key_share=True),
            )
            async with AsyncSession(engine) as claimant, claimant.begin():
                assert await _claim(claimant, runner) == second.id
        async with AsyncSession(engine) as claimant, claimant.begin():
            assert await _claim(claimant, runner) == first.id
    finally:
        await _cleanup(engine, pair)
        await engine.dispose()


@pytest.mark.parametrize('parent', ['chat', 'conversation'])
async def test_claim_releases_a_candidate_with_a_busy_parent_and_takes_another_chat(
    database_url: str,
    parent: Literal['chat', 'conversation'],
) -> None:
    engine = create_async_engine(database_url)
    runner = uuid4().hex
    pair = await _queued_pair(engine, runner)
    first, second = pair
    try:
        async with AsyncSession(engine) as holder, holder.begin():
            row = ConversationRecord if parent == 'chat' else EventConversationRecord
            identifier = first.chat_id if parent == 'chat' else first.conversation_id
            await holder.scalar(
                select(row).where(row.id == identifier).with_for_update(key_share=True),
            )
            async with AsyncSession(engine) as claimant, claimant.begin():
                assert await _claim(claimant, runner) == second.id
                async with AsyncSession(engine) as observer, observer.begin():
                    unlocked = await observer.scalar(
                        select(AgentRunRecord.id)
                        .where(AgentRunRecord.id == first.id)
                        .with_for_update(key_share=True, nowait=True),
                    )
                    assert unlocked == first.id
        async with AsyncSession(engine) as claimant, claimant.begin():
            assert await _claim(claimant, runner) == first.id
    finally:
        await _cleanup(engine, pair)
        await engine.dispose()


async def test_retry_missing_trigger_and_old_report_resend_do_not_deadlock(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import update

    from app.features.conversations.repositories.events import EventRepository
    from app.features.runs.repositories import repository as module
    from app.features.runs.sources.sqlalchemy import (
        AgentRunAttemptRecord,
        TriggerScheduleRecord,
    )

    engine = create_async_engine(database_url)
    runner = uuid4().hex
    pair = await _queued_pair(engine, runner)
    first, second = pair
    assert first.conversation_id is not None
    guid, clock = GUIDManager(), FakeClock()
    attempt_id, token = guid.generate(), 'historical-report'
    report_ready, claim_checked = asyncio.Event(), asyncio.Event()
    jobs = list[asyncio.Task[object]]()
    original_held = RunRepository._held
    original_try = module.try_lock_conversation
    original_trigger = EventRepository.trigger_for_run

    async def held(repository: RunRepository, identifier: UUID, secret: str) -> object:
        if identifier == attempt_id:
            report_ready.set()
            await claim_checked.wait()
        return await original_held(repository, identifier, secret)

    async def parent(session: AsyncSession, chat: UUID, conversation: UUID) -> bool:
        locked = await original_try(session, chat, conversation)
        if conversation == first.conversation_id:
            claim_checked.set()
        return locked

    async def trigger(
        repository: EventRepository,
        conversation: UUID,
        run: UUID,
    ) -> object:
        if run == first.id:
            claim_checked.set()
        return await original_trigger(repository, conversation, run)

    try:
        async with AsyncSession(engine) as session, session.begin():
            schedule = TriggerScheduleRecord(
                id=guid.generate(),
                chat_id=first.chat_id,
                agent='scout',
                rrule='FREQ=DAILY',
                time_zone='UTC',
                dtstart_at=clock.now(),
                next_run_at=clock.now(),
                status='active',
                kind='work',
                prompt='legacy retry',
                timeout_s=60,
                max_attempts=3,
                run_count=0,
                created_at=clock.now(),
                updated_at=clock.now(),
            )
            session.add(schedule)
            await session.flush()
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == first.id)
                .values(
                    schedule_id=schedule.id,
                    attempt_count=1,
                    max_attempts=3,
                    prompt='legacy retry',
                ),
            )
            session.add(
                AgentRunAttemptRecord(
                    id=attempt_id,
                    agent_run_id=first.id,
                    number=1,
                    executor_position=1,
                    runner=runner,
                    executor=f'{runner}/codex/main',
                    status='failed',
                    token_hash=module.hash_token(token),
                    lease_until=clock.now(),
                    deadline_at=clock.now() + timedelta(seconds=60),
                    started_at=clock.now(),
                    finished_at=clock.now(),
                ),
            )

        monkeypatch.setattr(RunRepository, '_held', held)
        monkeypatch.setattr(module, 'try_lock_conversation', parent)
        monkeypatch.setattr(EventRepository, 'trigger_for_run', trigger)

        async def resend() -> None:
            async with AsyncSession(engine) as session, session.begin():
                await session.execute(text("SET LOCAL lock_timeout = '2s'"))
                result = await RunRepository(session, guid).report(
                    attempt_id,
                    token,
                    'failed',
                    clock.now(),
                )
                assert result is not None
                assert result[1:] == (None, None)

        async def claim() -> UUID:
            async with AsyncSession(engine) as session, session.begin():
                return await _claim(session, runner)

        reporter = asyncio.create_task(resend())
        jobs.append(reporter)
        await asyncio.wait_for(report_ready.wait(), 5)
        claimant = asyncio.create_task(claim())
        jobs.append(claimant)
        await asyncio.wait_for(claim_checked.wait(), 5)
        assert await asyncio.wait_for(claimant, 5) == second.id
        await asyncio.wait_for(reporter, 5)
        async with AsyncSession(engine) as session, session.begin():
            assert (
                await EventRepository(session, guid, clock).trigger_for_run(
                    first.conversation_id,
                    first.id,
                )
                is None
            )
            assert await _claim(session, runner) == first.id
        async with AsyncSession(engine) as session:
            trigger_event = await EventRepository(session, guid, clock).trigger_for_run(
                first.conversation_id,
                first.id,
            )
            assert trigger_event is not None
            assert trigger_event.body == {'text': 'legacy retry', 'source': 'trigger'}
    finally:
        claim_checked.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await _cleanup(engine, pair)
        await engine.dispose()
