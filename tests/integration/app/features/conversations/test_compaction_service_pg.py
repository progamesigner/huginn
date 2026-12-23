import asyncio
from collections.abc import AsyncIterator
from typing import override
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text

from app.features.conversations.compaction import (
    CompactionService,
    ConversationCompactor,
)
from app.features.conversations.entities import Conversation
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventRecord,
)
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.llm import CompletionChunk, CompletionRequest, ModelRef, TextChunk
from lib.temporal import ClockManager
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.conversations.test_compaction_service import (
    FakeLLMContract,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def seed(
    database: DatabaseManager,
    chat: str | None = None,
    thread_key: str = '',
) -> Conversation:
    mapped_tables()
    async with database.transaction() as session:
        repo = ConversationRepository(session, GUIDManager(), ClockManager())
        conversation = await repo.get_or_create(
            'compact-before-call',
            chat or uuid4().hex,
            thread_key,
        )
        assert conversation.event_conversation_id is not None
        await repo.events.append(
            conversation.event_conversation_id,
            [
                EventDraft(
                    author='user',
                    actor_external_id='user',
                    body={'text': f'input {n}'},
                )
                for n in range(4)
            ],
        )
        return conversation


async def cleanup(database: DatabaseManager, identifier: object) -> None:
    async with database.transaction() as session:
        await session.execute(
            delete(ConversationRecord).where(ConversationRecord.id == identifier),
        )
    await database.dispose()


async def test_pre_call_compaction_releases_locks_and_excludes_inflight_inputs(
    database_url: str,
) -> None:
    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    original = await seed(database)
    snapshot = original.model_copy(update={'cutoff_seq': 4})

    class AppendingSummary(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            async with database.transaction() as session:
                await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
                await session.scalar(
                    select(ConversationRecord.id)
                    .where(ConversationRecord.id == original.id)
                    .with_for_update(key_share=True, nowait=True),
                )
                repo = ConversationRepository(session, guid, clock)
                assert original.event_conversation_id is not None
                await repo.events.append(
                    original.event_conversation_id,
                    [
                        EventDraft(
                            author='service',
                            api_key='push',
                            body={'text': 'inflight'},
                        ),
                    ],
                )
            yield TextChunk(text='{"summary":"timestamped recap"}')

    try:
        compactor = ConversationCompactor(
            database,
            guid,
            clock,
            CompactionService(
                FakeLLMContract(AppendingSummary([])),
                keep_turns=1,
                token_threshold=0,
                logger=make_logger(),
            ),
        )
        result = await compactor.prepare(snapshot, ModelRef(model='test'))
        assert result.compacted
        assert result.conversation.cutoff_seq == 4
        assert result.conversation.summary_seq == 6
        rendered = str(result.messages())
        assert 'input 2' in rendered
        assert 'input 3' not in rendered
        assert 'inflight' not in rendered
        async with database.session() as session:
            summary = await session.scalar(
                select(EventRecord).where(
                    EventRecord.conversation_id == original.event_conversation_id,
                    EventRecord.kind == 'summary',
                ),
            )
            assert summary is not None
            assert isinstance(summary.body, dict)
            assert summary.body['through_seq'] == 2
            assert 'covered' in summary.body
    finally:
        await cleanup(database, original.id)


async def test_summary_in_progress_cannot_change_a_reset_segment(
    database_url: str,
) -> None:
    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    original = await seed(database)

    class ResettingSummary(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            async with database.transaction() as session:
                repo = ConversationRepository(session, guid, clock)
                assert await repo.reset(original, original.compact_version) is not None
            yield TextChunk(text='{"summary":"stale"}')

    try:
        result = await ConversationCompactor(
            database,
            guid,
            clock,
            CompactionService(
                FakeLLMContract(ResettingSummary([])),
                keep_turns=1,
                token_threshold=0,
                logger=make_logger(),
            ),
        ).prepare(original, ModelRef(model='test'))
        assert not result.compacted
        async with database.session() as session:
            repo = ConversationRepository(session, guid, clock)
            fresh = await repo.find_by_chat(original.channel, original.chat_id)
            assert fresh is not None
            assert fresh.event_conversation_id != original.event_conversation_id
            assert await repo.read_events(fresh) == ()
    finally:
        await cleanup(database, original.id)


async def test_concurrent_compaction_has_one_winner_and_reuses_the_committed_summary(
    database_url: str,
) -> None:
    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    original = await seed(database)
    ready = asyncio.Event()
    arrivals = []

    class RacingSummary(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            arrivals.append(True)
            if len(arrivals) == 2:
                ready.set()
            await ready.wait()
            yield TextChunk(text='{"summary":"winner"}')

    try:
        compactor = ConversationCompactor(
            database,
            guid,
            clock,
            CompactionService(
                FakeLLMContract(RacingSummary([])),
                keep_turns=1,
                token_threshold=0,
                logger=make_logger(),
            ),
        )
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    compactor.prepare(original, ModelRef(model='test'))
                    for _ in range(2)
                ),
            ),
            10,
        )
        assert sorted(result.compacted for result in results) == [False, True]
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(EventRecord).where(
                        EventRecord.conversation_id == original.event_conversation_id,
                        EventRecord.kind == 'summary',
                    ),
                ),
            )
            assert len(rows) == 1
        assert len(arrivals) == 2
    finally:
        ready.set()
        await cleanup(database, original.id)


async def test_executor_schedule_compacts_before_run_creation_and_claim_only_renders(
    database_url: str,
) -> None:
    from datetime import timedelta
    from unittest.mock import AsyncMock, MagicMock

    from pydantic import SecretStr

    from app.core.config.registry import HuginnConfig
    from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
    from app.features.runs.repositories import RunRepository
    from app.features.runs.schedules import ScheduleService
    from app.features.runs.sources.sqlalchemy import (
        AgentRunRecord,
        TriggerScheduleRecord,
    )

    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    original = await seed(database)
    runner = uuid4().hex
    executor, schedule_id = f'{runner}/codex/main', uuid4()

    class BeforeCreation(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            self.requests.append(request)
            async with database.transaction() as session:
                assert (
                    await session.scalar(
                        select(AgentRunRecord.id).where(
                            AgentRunRecord.schedule_id == schedule_id,
                        ),
                    )
                    is None
                )
                await session.scalar(
                    select(ConversationRecord.id)
                    .where(ConversationRecord.id == original.id)
                    .with_for_update(key_share=True, nowait=True),
                )
            yield TextChunk(text='{"summary":"before scheduled run"}')

    client = BeforeCreation([])
    compactor = ConversationCompactor(
        database,
        guid,
        clock,
        CompactionService(
            FakeLLMContract(client),
            keep_turns=1,
            token_threshold=0,
            logger=make_logger(),
        ),
    )

    async def prepare(
        channel: str,
        chat: str,
        agent: str,
        thread_key: str,
    ) -> None:
        assert (channel, chat, agent) == (original.channel, original.chat_id, 'scout')
        assert thread_key == ''
        await compactor.prepare(original, ModelRef(model='test'))

    control = MagicMock()
    control.prepare = AsyncMock(side_effect=prepare)
    now = clock.now()
    try:
        async with database.transaction() as session:
            session.add(
                TriggerScheduleRecord(
                    id=schedule_id,
                    chat_id=original.id,
                    agent='scout',
                    rrule='FREQ=DAILY;COUNT=1',
                    time_zone='UTC',
                    dtstart_at=now,
                    next_run_at=now,
                    executor=executor,
                    kind='turn',
                    prompt='scheduled work',
                    timeout_s=60,
                    max_attempts=1,
                    run_count=0,
                    status='active',
                    created_at=now,
                    updated_at=now,
                ),
            )
        config = HuginnConfig(
            {
                RUNNERS.key: RunnerConfigList(
                    {runner: RunnerConfig(token=SecretStr('test'))},
                ),
            },
        )
        await ScheduleService(
            database,
            guid,
            clock,
            config,
            compaction=lambda: control,
        ).dispatch()
        assert len(client.requests) == 1
        async with database.transaction() as session:
            claimed = await RunRepository(session, guid).claim(
                runner,
                (executor,),
                clock.now(),
                timedelta(seconds=30),
            )
            assert claimed is not None
            assert isinstance(claimed.run.payload, dict)
            prompt = str(claimed.run.payload['prompt'])
            assert 'before scheduled run' in prompt
            assert 'input 3' in prompt
            assert 'scheduled work' in prompt
            assert 'input 0' not in prompt
        assert len(client.requests) == 1
    finally:
        await cleanup(database, original.id)


async def test_old_cutoff_compaction_cannot_regress_newer_global_coverage(
    database_url: str,
) -> None:
    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    original = await seed(database)
    entered, release = asyncio.Event(), asyncio.Event()

    class OldCutoff(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            self.requests.append(request)
            entered.set()
            await release.wait()
            yield TextChunk(text='{"summary":"old prefix"}')

    old_client = OldCutoff([])
    old = ConversationCompactor(
        database,
        guid,
        clock,
        CompactionService(
            FakeLLMContract(old_client),
            keep_turns=1,
            token_threshold=0,
            logger=make_logger(),
        ),
    )
    task = asyncio.create_task(
        old.prepare(
            original.model_copy(update={'cutoff_seq': 4}),
            ModelRef(model='test'),
        ),
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with database.transaction() as session:
            assert original.event_conversation_id is not None
            await ConversationRepository(session, guid, clock).events.append(
                original.event_conversation_id,
                [
                    EventDraft(
                        author='service',
                        api_key='push',
                        body={'text': 'new tail'},
                    ),
                ],
            )
        new = ConversationCompactor(
            database,
            guid,
            clock,
            CompactionService(
                FakeLLMContract(FakeLLM([[TextChunk(text='{"summary":"complete"}')]])),
                keep_turns=0,
                token_threshold=0,
                logger=make_logger(),
            ),
        )
        result = await new.prepare(original, ModelRef(model='test'))
        assert result.compacted
        release.set()
        old_result = await asyncio.wait_for(task, 5)
        assert not old_result.compacted
        assert old_result.conversation.cutoff_seq == 4
        assert 'complete' not in str(old_result.messages())
        assert 'new tail' not in str(old_result.messages())
        assert len(old_client.requests) == 1
        async with database.session() as session:
            summaries = list(
                await session.scalars(
                    select(EventRecord)
                    .where(
                        EventRecord.conversation_id == original.event_conversation_id,
                        EventRecord.kind == 'summary',
                    )
                    .order_by(EventRecord.seq),
                ),
            )
            assert len(summaries) == 1
            assert isinstance(summaries[0].body, dict)
            assert summaries[0].body['through_seq'] == 5
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await cleanup(database, original.id)


async def test_two_topics_that_compact_at_once_do_not_block_a_reply(
    database_url: str,
) -> None:
    database, guid, clock = (
        DatabaseManager({None: database_url}),
        GUIDManager(),
        ClockManager(),
    )
    ready, arrivals = asyncio.Event(), list[bool]()

    class RacingSummary(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            arrivals.append(True)
            if len(arrivals) == 2:
                ready.set()
            await ready.wait()
            yield TextChunk(text='{"summary":"folded"}')

    chat = uuid4().hex
    topics = [await seed(database, chat, topic) for topic in ('1', '2')]
    try:
        compactor = ConversationCompactor(
            database,
            guid,
            clock,
            CompactionService(
                FakeLLMContract(RacingSummary([])),
                keep_turns=1,
                token_threshold=0,
                logger=make_logger(),
            ),
        )
        results = await asyncio.wait_for(
            asyncio.gather(
                *(compactor.prepare(topic, ModelRef(model='test')) for topic in topics),
            ),
            10,
        )
        # NOTE: both prepare a history to answer with, whether or not their fold landed
        assert {result.conversation.thread_key for result in results} == {'1', '2'}
        assert any(result.compacted for result in results)
        async with database.session() as session:
            for topic, result in zip(topics, results, strict=True):
                folded = await session.scalar(
                    select(func.count())
                    .select_from(EventRecord)
                    .where(
                        EventRecord.conversation_id == topic.event_conversation_id,
                        EventRecord.kind == 'summary',
                    ),
                )
                assert folded == int(result.compacted)
    finally:
        ready.set()
        await cleanup(database, topics[0].id)
