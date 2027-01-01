"""Each source keeps its own lease, retry and delivery rules in the shared queue."""

import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, event, func, insert, select

from app.contracts.channels import InboundMessage
from app.contracts.runs import (
    RUN_LEASE,
    TURN_LEASE,
    DelegatedTurn,
    DelegatedTurnError,
    QueuedTurn,
    RunnerUnavailableError,
    RunOrigin,
)
from app.core.channels import topic_key
from app.core.config.registry import HuginnConfig
from app.core.exceptions import RunCancelledError
from app.core.streaming import SIGNALS
from app.features.agents.contracts import RunGuidance
from app.features.agents.entities import (
    RoutingContext,
    RoutingPolicy,
    SelectionPolicy,
    TurnPrompt,
    TurnRequest,
)
from app.features.conversations.providers import EventDraft, EventRepository, lock_chats
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventRecord,
)
from app.features.runs.background import TurnWorker
from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.runs.entities import (
    ADMIN,
    AttemptStatus,
    ClaimedAttempt,
    FailureReason,
    Lease,
    Run,
    RunSpec,
)
from app.features.runs.inputs import TurnInputs
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.services import RunService, Signals
from app.features.runs.sources.sqlalchemy import (
    AgentRunRecord,
    AgentRunSteerRecord,
    TurnInputRecord,
)
from app.features.runs.turns import TurnDelegate
from lib.database import DatabaseManager
from tests.helpers.logging import make_logger
from tests.integration.app.features.runs.test_turn_claims_pg import Turn

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Queue(Turn):
    async def queue_source(self, source: str, *, keyed: bool = True) -> None:
        await self.start()
        async with self.database.transaction() as session:
            row = await session.get(AgentRunRecord, self.run)
            assert row is not None
            assert row.chat_id is not None
            row.created_by = source + (self.chat if source == 'telegram:' else 'claims')
            row.kind = 'job' if source == 'job:' else 'turn'
            row.topic_key = topic_key(row.chat_id, '') if keyed else None
            row.status = 'queued'
            row.max_attempts = 3
            row.attempt_count = 0
            row.payload = {'request': 'example'}
            row.not_before_at = self.clock.now()
            if source == 'telegram:':
                session.add(
                    TurnInputRecord(
                        id=uuid4(),
                        run_id=row.id,
                        channel=self.chat,
                        update_id=10,
                        message={'text': 'hello'},
                        event_id=None,
                    ),
                )

    async def take(self, source: str, now: datetime | None = None) -> QueuedTurn | None:
        async with self.database.transaction() as session:
            return await TurnRepository(session, self.guid).claim(
                now or self.clock.now(),
                topic=source != 'job:',
                sources=(source + self.chat if source == 'telegram:' else source,),
            )

    def service(self) -> RunService:
        return RunService(
            self.database,
            self.guid,
            self.clock,
            MagicMock(),
            None,
            make_logger(),
            Signals(),
            MagicMock(),
            MagicMock(),
        )

    async def row(self) -> AgentRunRecord:
        async with self.database.session() as session:
            row = await session.get(AgentRunRecord, self.run)
            assert row is not None
            return row

    async def scrubbed(self) -> bool:
        async with self.database.session() as session:
            return bool(
                await session.scalar(
                    select(TurnInputRecord.message.is_(None)).where(
                        TurnInputRecord.run_id == self.run,
                        TurnInputRecord.update_id == 10,
                    ),
                ),
            )


@pytest.fixture
async def queue(database_url: str) -> AsyncIterator[Queue]:
    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda _: True},
    )
    try:
        yield Queue(database)
    finally:
        await database.dispose()


@pytest.fixture
async def claimed_update(queue: Queue) -> AsyncIterator[TurnRequest]:
    message = InboundMessage(
        channel=queue.chat,
        chat='1',
        id='1',
        event='10',
        kind='telegram',
        text='hello',
    )
    await TurnInputs(queue.database, queue.guid, queue.clock).enqueue(message, 'scout')
    first = await queue.take('telegram:')
    assert first is not None
    yield TurnRequest(
        channel=message.channel,
        chat=message.chat,
        claim=first.claim,
        policy=RoutingPolicy(agent='scout'),
        prompts=(TurnPrompt(text=message.text, actor='u', update_id=10),),
    )
    async with queue.database.transaction() as session:
        await session.execute(
            delete(ConversationRecord).where(ConversationRecord.channel == queue.chat),
        )


async def test_fixed_route_needs_one_transaction_and_validates_replay_first(
    queue: Queue,
    claimed_update: TurnRequest,
) -> None:
    origin = RunOrigin(agent='scout', actor='u', channel=queue.chat, chat='1')
    route = AsyncMock(return_value=(origin, 60))
    invalid = claimed_update.model_copy(update={'input_events': (uuid4(),)})
    with pytest.raises(ValueError, match='Input events must belong'):
        await queue.store.start(
            invalid,
            'scout',
            origin=origin,
            timeout_s=60,
            route=route,
        )
    route.assert_not_awaited()
    database = queue.database
    with patch.object(database, 'transaction', wraps=database.transaction) as begin:
        result = await queue.store.start(
            claimed_update,
            'scout',
            origin=origin,
            timeout_s=60,
            route=route,
        )
    route.assert_awaited_once_with(RoutingContext(current=claimed_update.prompts))
    assert begin.call_count == 1
    assert result.claim == claimed_update.claim


@pytest.mark.parametrize('stop', [True, False], ids=['stop', 'takeover'])
async def test_fixed_route_rechecks_ownership_before_linking_input(
    queue: Queue,
    claimed_update: TurnRequest,
    stop: bool,
) -> None:
    claim = claimed_update.claim
    assert claim is not None
    origin = RunOrigin(agent='scout', actor='u', channel=queue.chat, chat='1')

    async def route(_: RoutingContext) -> tuple[RunOrigin, int]:
        if stop:
            async with queue.database.transaction() as session:
                await RunRepository(session, queue.guid).cancel(
                    ADMIN,
                    claim.run,
                    queue.clock.now(),
                )
        else:
            second = await queue.take(
                'telegram:',
                queue.clock.now() + TURN_LEASE,
            )
            assert second is not None
            assert second.claim.number > claim.number
        return origin, 60

    with pytest.raises(RunCancelledError):
        await queue.store.start(
            claimed_update,
            'scout',
            origin=origin,
            timeout_s=60,
            route=route,
        )
    async with queue.database.session() as session:
        item = await session.scalar(
            select(TurnInputRecord).where(TurnInputRecord.run_id == claim.run),
        )
        assert item is not None
        assert item.event_id is None


@pytest.mark.parametrize('fixed', [True, False], ids=['fixed', 'dynamic'])
async def test_claimed_route_binds_the_segment_open_after_a_reset(
    queue: Queue,
    claimed_update: TurnRequest,
    fixed: bool,
) -> None:
    origin = RunOrigin(agent='scout', actor='u', channel=queue.chat, chat='1')
    request = claimed_update
    if not fixed:
        policy = RoutingPolicy(
            selection=SelectionPolicy(fallback='scout', history_turns=2),
        )
        request = request.model_copy(update={'policy': policy})
    segments = []

    async def route(_: RoutingContext) -> tuple[RunOrigin, int]:
        async with queue.database.transaction() as session:
            repo = ConversationRepository(session, queue.guid, queue.clock)
            chat = await repo.get_or_create(origin.channel, origin.chat)
            if not segments:
                chat = await repo.reset(chat, chat.compact_version)
                assert chat is not None
            segments.append(chat.event_conversation_id)
        return origin, 60

    async with asyncio.timeout(15):
        result = await queue.store.start(
            request,
            'scout',
            origin=origin,
            timeout_s=60,
            route=route,
        )
    assert result.first_seq == 1
    assert segments == [result.conversation_id] * (1 if fixed else 2)


@pytest.mark.parametrize('source', ['http:', 'telegram:', 'job:'])
async def test_sweep_leaves_a_replayable_turn_for_takeover(
    queue: Queue,
    source: str,
) -> None:
    await queue.queue_source(source, keyed=source != 'job:')
    first = await queue.take(source)
    assert first is not None
    assert first.claim.run == queue.run
    lease = RUN_LEASE if source == 'job:' else TURN_LEASE
    assert first.lease == lease
    later = queue.clock.now() + lease
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid).sweep(later)
    second = await queue.take(source, later)
    assert second is not None
    assert second.abandoned
    assert second.claim.number > first.claim.number
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(first, None, later)
    assert (await queue.row()).finished_at is None
    if source == 'telegram:':
        assert not await queue.scrubbed()
    await queue.cancel()
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid).sweep(later + lease)
    assert (await queue.row()).finished_at is not None
    if source == 'telegram:':
        assert await queue.scrubbed()
    if source == 'http:':
        assert (await queue.row()).output == {
            'http_pending': {
                'run': str(queue.run),
                'channel': 'claims',
                'status': 'cancelled',
                'claim': second.claim.number,
            },
        }


@pytest.mark.parametrize('source', ['http:', 'telegram:'])
async def test_a_chat_error_is_final_without_a_model_retry(
    queue: Queue,
    source: str,
) -> None:
    await queue.queue_source(source)
    claimed = await queue.take(source)
    assert claimed is not None
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(claimed, 'refused', queue.clock.now())
        await turns.end(claimed, 'refused', queue.clock.now())
    assert (await queue.row()).status == 'failed'
    async with queue.database.session() as session:
        notices = list(
            await session.scalars(
                select(EventRecord.id).where(
                    EventRecord.agent_run_id == queue.run,
                    EventRecord.kind == 'notice',
                ),
            ),
        )
    assert len(notices) == int(source == 'telegram:')
    if source == 'telegram:':
        assert await queue.scrubbed()


@pytest.mark.parametrize('takeover', [False, True])
async def test_telegram_failure_after_activity_does_not_report_a_restart(
    queue: Queue,
    takeover: bool,
) -> None:
    await queue.queue_source('telegram:')
    turn = await queue.take('telegram:')
    assert turn is not None
    async with queue.database.transaction() as session:
        run = await session.get(AgentRunRecord, queue.run)
        assert run is not None
        assert run.conversation_id is not None
        await EventRepository(session, queue.guid, queue.clock.now()).append(
            run.conversation_id,
            [
                EventDraft(
                    kind='tool_call',
                    agent=run.agent,
                    author='agent',
                    agent_run_id=run.id,
                    body={'name': 'check', 'call_id': 'one'},
                ),
            ],
        )
    now = queue.clock.now()
    if takeover:
        now += TURN_LEASE
        turn = await queue.take('telegram:', now)
        assert turn is not None
        assert turn.abandoned
        assert turn.blocked
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(turn, 'TimeoutError', now)
        body = await session.scalar(
            select(EventRecord.body).where(
                EventRecord.agent_run_id == queue.run,
                EventRecord.kind == 'notice',
            ),
        )
        assert isinstance(body, dict)
        assert body['code'] == 'message_failed_midway'


async def test_http_outcome_is_private_and_wakes_only_on_commit(queue: Queue) -> None:
    await queue.queue_source('http:')
    with SIGNALS.subscribe('http:finished') as wake:
        async with queue.database.transaction() as session:
            runs = RunRepository(session, queue.guid)
            detail = await runs.detail(ADMIN, queue.run)
            assert detail is not None
            assert detail.run.payload == {}
            run = await runs.cancel(ADMIN, queue.run, queue.clock.now())
            assert run is not None
            assert run.output is None
            assert not wake.is_set()
        assert wake.is_set()
    row = await queue.row()
    assert row.payload == {}
    assert row.output == {
        'http_pending': {
            'run': str(row.id),
            'channel': 'claims',
            'status': 'cancelled',
            'claim': None,
        },
    }


async def test_an_old_direct_http_run_is_not_replayed(queue: Queue) -> None:
    await queue.queue_source('http:', keyed=False)
    assert await queue.take('http:') is None
    await queue.cancel()


async def test_cancelled_input_is_scrubbed_in_the_stop_transaction(
    queue: Queue,
) -> None:
    await queue.queue_source('telegram:')
    async with queue.database.session() as session:
        await RunRepository(session, queue.guid).cancel(
            ADMIN,
            queue.run,
            queue.clock.now(),
        )
        await session.rollback()
    assert not await queue.scrubbed()
    await queue.cancel()
    assert await queue.scrubbed()


async def test_expired_jobs_are_never_claimed(queue: Queue) -> None:
    await queue.queue_source('job:', keyed=False)
    now = queue.clock.now()
    await queue.put(expires_at=now - timedelta(seconds=1), notify_policy='failure')
    assert await queue.take('job:') is None
    async with queue.database.transaction() as session:
        runs = RunRepository(session, queue.guid)
        await runs.sweep(now)
        await runs.sweep(now)
    assert (await queue.row()).status == 'failed'
    async with queue.database.session() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(EventRecord.id).where(
                            EventRecord.agent_run_id == queue.run,
                            EventRecord.kind == 'notice',
                        ),
                    ),
                ),
            )
            == 1
        )


async def test_a_saved_job_is_settled_once_after_handover(queue: Queue) -> None:
    await queue.queue_source('job:', keyed=False)
    await queue.put(notify_policy='finish')
    first = await queue.take('job:')
    assert first is not None
    queue.started[-1] = queue.execution.model_copy(update={'claim': first.claim})
    await queue.answer()
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).hand_over(first, queue.clock.now())
    second = await queue.take('job:')
    assert second is not None
    assert second.saved == 'Done.'
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(first, None, queue.clock.now())
        await turns.end(second, None, queue.clock.now())
        await turns.end(second, None, queue.clock.now())
    assert (await queue.row()).output == {'text': 'Done.'}
    async with queue.database.session() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(EventRecord.id).where(
                            EventRecord.agent_run_id == queue.run,
                            EventRecord.author == 'agent',
                        ),
                    ),
                ),
            )
            == 2
        )


async def test_a_failed_http_settlement_rolls_back_its_wake_and_payload_clear(
    queue: Queue,
) -> None:
    await queue.queue_source('http:')
    turn = await queue.take('http:')
    assert turn is not None
    assert turn.payload == {'request': 'example'}
    with SIGNALS.subscribe('http:finished') as wake:
        async with queue.database.session() as session:
            await TurnRepository(session, queue.guid).end(turn, None, queue.clock.now())
            await session.rollback()
        assert not wake.is_set()
    assert (await queue.row()).payload == {'request': 'example'}
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(turn, None, queue.clock.now())
    assert (await queue.row()).output == {
        'http_pending': {
            'run': str(queue.run),
            'channel': 'claims',
            'status': 'succeeded',
            'claim': turn.claim.number,
        },
    }


@pytest.mark.parametrize('code', [None, 'message_processing_failed', 'command.steered'])
async def test_only_a_durable_failure_notice_prevents_replay(
    queue: Queue,
    code: str | None,
) -> None:
    await queue.queue_source('telegram:')
    turn = await queue.take('telegram:')
    assert turn is not None
    async with queue.database.transaction() as session:
        run = await session.get(AgentRunRecord, queue.run)
        assert run is not None
        assert run.conversation_id is not None
        marker = uuid4()
        if code:
            (event,) = await EventRepository(
                session,
                queue.guid,
                queue.clock.now(),
            ).append(
                run.conversation_id,
                [
                    EventDraft(
                        kind='notice',
                        author='system',
                        agent_run_id=run.id,
                        body={
                            'code': code,
                            'params': {},
                            'delivery': {'enabled': True},
                        },
                    ),
                ],
            )
            marker = event.id
        run.output = {'telegram_failure_event': str(marker)}
    later = queue.clock.now() + TURN_LEASE
    claimed = await queue.take('telegram:', later)
    assert claimed is not None
    assert claimed.blocked is (code == 'message_processing_failed')
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(claimed, 'refused', later)
        await turns.end(claimed, 'refused', later)
        notices = list(
            await session.scalars(
                select(EventRecord.id).where(
                    EventRecord.agent_run_id == queue.run,
                    EventRecord.kind == 'notice',
                ),
            ),
        )
        assert len(notices) == (2 if code == 'command.steered' else 1)
    assert await queue.scrubbed()


async def test_telegram_failure_quotes_the_input_even_after_scrubbing(
    queue: Queue,
) -> None:
    await queue.queue_source('telegram:')
    turn = await queue.take('telegram:')
    assert turn is not None
    async with queue.database.transaction() as session:
        inbound = await session.scalar(
            select(TurnInputRecord).where(TurnInputRecord.run_id == queue.run),
        )
        assert inbound is not None
        (event,) = await EventRepository(session, queue.guid, queue.clock.now()).append(
            queue.execution.conversation_id,
            [
                EventDraft(
                    author='user',
                    actor_external_id='person',
                    body={'text': 'hello'},
                ),
            ],
        )
        inbound.event_id = event.id
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(
            turn,
            'refused',
            queue.clock.now(),
        )
    assert await queue.scrubbed()
    async with queue.database.session() as session:
        assert (
            await session.scalar(
                select(EventRecord.reply_to_id).where(
                    EventRecord.agent_run_id == queue.run,
                    EventRecord.kind == 'notice',
                ),
            )
            == event.id
        )


async def _delegations(queue: Queue) -> tuple[QueuedTurn, list[UUID]]:
    await queue.queue_source('telegram:')
    first = await queue.take('telegram:')
    assert first is not None
    queue.started[-1] = queue.execution.model_copy(update={'claim': first.claim})
    async with queue.database.transaction() as session:
        runs = RunRepository(session, queue.guid)
        children = []
        for kind in ('turn', 'work'):
            child, _ = await runs.create(
                RunSpec(
                    kind=kind,
                    executors=(f'claims/codex/{queue.chat}',),
                    payload={'prompt': 'help'},
                    origin=('claims', queue.chat),
                    origin_scope=queue.origin,
                ),
                'agent:scout',
                None,
                queue.clock.now(),
            )
            children.append(child.id)
    return first, children


async def test_failure_and_runner_stop_commit_together(queue: Queue) -> None:
    turn, (child, independent) = await _delegations(queue)
    async with queue.database.transaction() as session:
        claimed = await RunRepository(session, queue.guid).claim(
            'claims',
            [f'claims/codex/{queue.chat}'],
            queue.clock.now(),
            RUN_LEASE,
        )
        assert claimed is not None
        assert claimed.run.id == child

    service = queue.service()
    worker = TurnWorker(
        (),
        lambda: queue.database,
        lambda: service,
        lambda: None,
        service.signals,
        queue.guid,
        queue.clock,
        make_logger(),
    )

    async def statuses() -> list[str]:
        async with queue.database.session() as session:
            rows = await session.execute(
                select(AgentRunRecord.id, AgentRunRecord.status).where(
                    AgentRunRecord.id.in_([queue.run, child, independent]),
                ),
            )
            states = dict(rows.tuples().all())
            return [states[queue.run], states[child], states[independent]]

    async def committed(run: Run) -> None:
        assert run.id == child
        assert await statuses() == ['failed', 'cancelled', 'queued']

    with patch.object(service, 'stopped', side_effect=committed) as stopped:
        with (
            patch.object(service, '_queue_controls', side_effect=ConnectionError),
            pytest.raises(ConnectionError),
        ):
            await worker._end(turn, 'TimeoutError')
        stopped.assert_not_awaited()
        assert await statuses() == ['running', 'running', 'queued']
        assert not await queue.scrubbed()
        await worker._end(turn, 'TimeoutError')
        await worker._end(turn, 'TimeoutError')
        stopped.assert_awaited_once()
        assert await queue.scrubbed()


async def test_takeover_stops_only_the_abandoned_delegation(queue: Queue) -> None:
    _, children = await _delegations(queue)
    retry = await queue.take('telegram:', queue.clock.now() + TURN_LEASE)
    assert retry is not None
    assert not retry.blocked
    async with queue.database.session() as session:
        abandoned = await session.get(AgentRunRecord, children[0])
        independent = await session.get(AgentRunRecord, children[1])
        assert abandoned is not None
        assert abandoned.status == 'cancelled'
        assert abandoned.finished_at is not None
        assert independent is not None
        assert independent.status == 'queued'


async def _works(queue: Queue) -> tuple[QueuedTurn, ClaimedAttempt]:
    """A chat turn whose runner has begun."""
    turn, (_, independent) = await _delegations(queue)
    async with queue.database.transaction() as session:
        await session.execute(
            delete(AgentRunRecord).where(AgentRunRecord.id == independent),
        )
    return turn, await _runner_takes(queue)


async def _reports(
    queue: Queue,
    held: ClaimedAttempt,
    status: AttemptStatus,
    text: str = 'Fine.',
    reason: FailureReason | None = None,
) -> None:
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid).report(
            held.attempt.id,
            held.token,
            status,
            queue.clock.now(),
            output={'text': text},
            reason=reason,
        )


async def _taken_over(queue: Queue, turn: QueuedTurn) -> QueuedTurn:
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).hand_over(turn, queue.clock.now())
    taken = await queue.take('telegram:')
    assert taken is not None
    assert taken.claim.number != turn.claim.number
    return taken


def _delegate(queue: Queue) -> TurnDelegate:
    cooldowns = MagicMock()
    cooldowns.cooled = AsyncMock(return_value={})
    service = queue.service()
    service.config = HuginnConfig(
        sections={
            RUNNERS.key: RunnerConfigList(
                {'claims': RunnerConfig(token=SecretStr('t'))},
            ),
        },
    )
    return TurnDelegate(
        lambda: service,
        queue.database,
        queue.guid,
        queue.clock,
        cooldowns,
        logger=make_logger(),
    )


def _delegated(
    queue: Queue,
    turn: QueuedTurn,
    delegate: TurnDelegate | None = None,
    harnesses: tuple[str, ...] | None = None,
) -> asyncio.Task[DelegatedTurn]:
    if harnesses is None:
        harnesses = () if turn.claim.begun else ('codex',)
    return asyncio.create_task(
        (delegate or _delegate(queue)).run(
            queue.origin.model_copy(
                update={'run_id': turn.claim.run, 'run_claim': turn.claim},
            ),
            tuple(f'claims/{harness}/{queue.chat}' for harness in harnesses),
            'help',
            instructions=None,
            resume=False,
            timeout_s=60,
            claim_timeout_s=1,
            guidance=RunGuidance(queue.runs, turn.claim).take,
        ),
    )


async def _runner_takes(queue: Queue) -> ClaimedAttempt:
    async with asyncio.timeout(10):
        while True:
            async with queue.database.transaction() as session:
                held = await RunRepository(session, queue.guid).claim(
                    'claims',
                    [f'claims/codex/{queue.chat}'],
                    queue.clock.now(),
                    RUN_LEASE,
                )
            if held is not None:
                return held
            await asyncio.sleep(0.05)


async def _children(queue: Queue) -> list[str]:
    async with queue.database.session() as session:
        return list(
            await session.scalars(
                select(AgentRunRecord.status).where(
                    AgentRunRecord.parent_run_id == queue.run,
                    AgentRunRecord.kind == 'turn',
                ),
            ),
        )


@pytest.mark.parametrize('before', [False, True])
async def test_takeover_uses_the_answer_of_the_run_that_began(
    queue: Queue,
    *,
    before: bool,
) -> None:
    turn, held = await _works(queue)
    if before:
        await _reports(queue, held, 'succeeded')
    taken = await _taken_over(queue, turn)
    assert not taken.blocked
    answering = _delegated(queue, taken)
    if not before:
        await asyncio.sleep(0.5)
        assert not answering.done()
        await _reports(queue, held, 'succeeded')
    async with asyncio.timeout(10):
        assert (await answering).text == 'Fine.'
    assert await _children(queue) == ['succeeded']


@pytest.mark.parametrize('limited', [False, True])
async def test_takeover_goes_on_from_a_run_that_failed(
    queue: Queue,
    *,
    limited: bool,
) -> None:
    turn, held = await _works(queue)
    reason = 'rate_limited' if limited else None
    await _reports(queue, held, 'failed', reason=reason)
    taken = await _taken_over(queue, turn)
    delegate = _delegate(queue)
    later = queue.clock.now() + timedelta(hours=1)
    delegate.cooldowns.cooled = AsyncMock(return_value={held.attempt.executor: later})
    with pytest.raises(RunnerUnavailableError if limited else DelegatedTurnError):
        await _delegated(queue, taken, delegate)


@pytest.mark.parametrize(
    ('ending', 'ahead'),
    [(None, 0), ('succeeded', 0), ('failed', -60), ('failed', 60)],
)
async def test_takeover_rereads_only_steers_the_begun_run_never_had(
    queue: Queue,
    ending: AttemptStatus | None,
    ahead: int,
) -> None:
    turn, held = await _works(queue)
    await queue.service().steer(ADMIN, queue.run, 'also lint')
    await queue.runs.take_steers(turn.claim, held.run.id)
    if ending is not None:
        await _reports(queue, held, ending)
        async with queue.database.transaction() as session:
            row = await session.get(AgentRunRecord, held.run.id)
            assert row is not None
            assert row.finished_at is not None
            # NOTE: the clock of the worker that took the report may differ
            row.finished_at += timedelta(seconds=ahead)
        await queue.service().steer(ADMIN, queue.run, 'do not publish')
        await queue.runs.take_steers(turn.claim)
    taken = await _taken_over(queue, turn)
    assert [item.text for item in await queue.runs.take_steers(taken.claim)] == (
        ['do not publish'] if ending == 'failed' else []
    )


async def test_a_taken_over_turn_goes_on_to_a_new_run(queue: Queue) -> None:
    turn, held = await _works(queue)
    taken = await _taken_over(queue, turn)
    delegate = _delegate(queue)
    limited = held.attempt.executor

    async def cooled(names: Iterable[str], _: datetime) -> dict[str, datetime]:
        later = queue.clock.now() + timedelta(hours=1)
        return {name: later for name in names if name == limited}

    with patch.object(delegate.cooldowns, 'cooled', cooled):
        first = _delegated(queue, taken, delegate)
        await _reports(queue, held, 'failed', reason='rate_limited')
        async with asyncio.timeout(10):
            with pytest.raises(RunnerUnavailableError):
                await first
        second = _delegated(queue, taken, delegate, ('claude', 'codex'))
        fresh = await _runner_takes(queue)
        assert fresh.run.id != held.run.id
        await _reports(queue, fresh, 'succeeded', 'New.')
        async with asyncio.timeout(10):
            assert (await second).text == 'New.'


async def _next_executor_works(queue: Queue) -> tuple[QueuedTurn, ClaimedAttempt]:
    """A chat turn whose first executor failed and whose second has begun."""
    turn, held = await _works(queue)
    await _reports(queue, held, 'failed')
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid).create(
            RunSpec(
                kind='turn',
                executors=(f'claims/codex/{queue.chat}',),
                payload={'prompt': 'help'},
                origin=('claims', queue.chat),
                origin_scope=queue.origin,
            ),
            'agent:scout',
            None,
            queue.clock.now(),
        )
    return turn, await _runner_takes(queue)


async def test_takeover_waits_for_the_next_executor_of_the_chain(queue: Queue) -> None:
    turn, held = await _next_executor_works(queue)
    taken = await _taken_over(queue, turn)
    assert not taken.blocked
    answering = _delegated(queue, taken)
    await _reports(queue, held, 'succeeded')
    async with asyncio.timeout(10):
        assert (await answering).text == 'Fine.'


async def test_a_run_that_failed_after_takeover_leaves_no_executor_to_try(
    queue: Queue,
) -> None:
    turn, held = await _next_executor_works(queue)
    delegate = _delegate(queue)
    limited = f'claims/claude/{queue.chat}'

    async def cooled(names: Iterable[str], _: datetime) -> dict[str, datetime]:
        later = queue.clock.now() + timedelta(hours=1)
        return {name: later for name in names if name == limited}

    with patch.object(delegate.cooldowns, 'cooled', cooled):
        taken = await _taken_over(queue, turn)
        answering = _delegated(queue, taken, delegate)
        await asyncio.sleep(0.5)
        await _reports(queue, held, 'failed')
        async with asyncio.timeout(10):
            with pytest.raises(DelegatedTurnError):
                await answering


async def test_takeover_never_goes_back_to_an_answer_before_the_last_run(
    queue: Queue,
) -> None:
    turn, held = await _works(queue)
    await _reports(queue, held, 'succeeded', 'Old.')
    second = _delegated(queue, turn)
    fresh = await _runner_takes(queue)
    await _reports(queue, fresh, 'failed')
    await asyncio.wait({second}, timeout=10)
    assert isinstance(second.exception(), DelegatedTurnError)
    taken = await _taken_over(queue, turn)
    assert taken.claim.begun is not None
    assert taken.claim.begun.id == fresh.run.id


async def test_takeover_never_waits_for_a_speaker_of_a_discussion(
    queue: Queue,
) -> None:
    turn, held = await _works(queue)
    async with queue.database.transaction() as session:
        row = await session.get(AgentRunRecord, held.run.id)
        assert row is not None
        assert isinstance(row.origin_scope, dict)
        row.origin_scope = {**row.origin_scope, 'discussion': True}
    taken = await _taken_over(queue, turn)
    assert taken.blocked
    assert taken.claim.begun is None


async def test_takeover_waits_for_the_new_session_of_the_run(queue: Queue) -> None:
    turn, held = await _works(queue)
    async with queue.database.transaction() as session:
        row = await session.get(AgentRunRecord, held.run.id)
        assert row is not None
        row.resumes = True
        row.payload = {'prompt': 'help', 'session': 'gone'}
    answering = _delegated(queue, await _taken_over(queue, turn))
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid).report(
            held.attempt.id,
            held.token,
            'failed',
            queue.clock.now(),
            error='no conversation found',
            lost='untouched',
        )
    again = await _runner_takes(queue)
    assert (again.run.id, again.attempt.number) == (held.run.id, 2)
    await _reports(queue, again, 'succeeded')
    async with asyncio.timeout(10):
        assert (await answering).text == 'Fine.'
    assert await _children(queue) == ['succeeded']


async def test_a_continuation_never_gets_the_answer_before_its_card(
    queue: Queue,
) -> None:
    turn, held = await _works(queue)
    await _reports(queue, held, 'succeeded', 'Before.')
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(turn, None, queue.clock.now())
        chat = (await queue.row()).chat_id
        assert chat is not None
        await turns.continuation(
            chat,
            queue.origin.model_copy(update={'run_id': queue.run}),
            'Yes',
            None,
            queue.clock.now(),
        )
    source = f'continuation:{queue.origin.channel}'
    for taken_over in (False, True):
        async with queue.database.transaction() as session:
            turns = TurnRepository(session, queue.guid)
            taken = await turns.claim(queue.clock.now(), topic=True, sources=(source,))
            assert taken is not None
            assert taken.abandoned == taken_over
            assert taken.claim.run != queue.run
            assert taken.claim.begun is None
            await turns.hand_over(taken, queue.clock.now())
    answering = _delegated(queue, taken)
    fresh = await _runner_takes(queue)
    await _reports(queue, fresh, 'succeeded', 'After.')
    async with asyncio.timeout(10):
        assert (await answering).text == 'After.'


@pytest.mark.parametrize('ending', ['failed', 'cancelled'])
async def test_a_run_that_ends_right_after_takeover_is_not_repeated(
    queue: Queue,
    ending: str,
) -> None:
    turn, held = await _works(queue)
    taken = await _taken_over(queue, turn)
    if ending == 'cancelled':
        await queue.service().cancel(ADMIN, held.run.id)
    await _reports(queue, held, 'failed')
    answering = _delegated(queue, taken)
    async with asyncio.timeout(10):
        if ending == 'failed':
            with pytest.raises(DelegatedTurnError):
                await answering
        else:
            assert (await answering).ending == 'cancelled'
    assert await _children(queue) == [ending]


async def test_a_renewal_that_waited_for_the_takeover_goes_on(queue: Queue) -> None:
    turn, held = await _works(queue)
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).hand_over(turn, queue.clock.now())

    async def renews() -> Lease:
        async with queue.database.transaction() as session:
            renewed = await RunRepository(session, queue.guid).renew(
                held.attempt.id,
                held.token,
                queue.clock,
                RUN_LEASE,
            )
        assert renewed is not None
        return renewed[0]

    async with queue.database.transaction() as session:
        taken = await TurnRepository(session, queue.guid).claim(
            queue.clock.now(),
            topic=True,
            sources=(f'telegram:{queue.chat}',),
        )
        assert taken is not None
        renewing = asyncio.create_task(renews())
        await asyncio.sleep(1)
        assert not renewing.done()
    assert not (await renewing).cancelled


@pytest.mark.parametrize('stopped', [False, True])
async def test_only_a_stop_cancels_the_run_of_an_interrupted_turn(
    queue: Queue,
    *,
    stopped: bool,
) -> None:
    turn, held = await _works(queue)
    taken = await _taken_over(queue, turn)
    answering = _delegated(queue, taken)
    await asyncio.sleep(0.5)
    if stopped:
        await queue.cancel()
    answering.cancel()
    with pytest.raises(asyncio.CancelledError):
        await answering
    assert await _children(queue) == ['cancelled' if stopped else 'running']
    await _reports(queue, held, 'succeeded')


@pytest.mark.parametrize('limit', [60, 1800])
async def test_takeover_keeps_the_time_limit_of_the_run(
    queue: Queue,
    limit: int,
) -> None:
    turn, held = await _works(queue)
    async with queue.database.transaction() as session:
        row = await session.get(AgentRunRecord, held.run.id)
        assert row is not None
        row.created_at -= timedelta(minutes=2)
        row.timeout_s = limit
    answering = _delegated(queue, await _taken_over(queue, turn))
    if limit > 120:
        await asyncio.sleep(0.5)
        await _reports(queue, held, 'succeeded')
    async with asyncio.timeout(10):
        ending = (await answering).ending
    assert ending == ('complete' if limit > 120 else 'timeout')
    assert await _children(queue) == ['succeeded' if limit > 120 else 'cancelled']


async def _guided(queue: Queue, *texts: str) -> tuple[QueuedTurn, ClaimedAttempt]:
    """A chat turn whose runner has begun, and what the person has said since."""
    turn, held = await _works(queue)
    for text in texts:
        await queue.service().steer(ADMIN, queue.run, text)
    return await _taken_over(queue, turn), held


async def _heard(queue: Queue, held: ClaimedAttempt) -> list[str]:
    async with queue.database.session() as session:
        steers = await RunRepository(session, queue.guid).pending_steers(held.run.id)
    return [steer.text for steer in steers]


async def test_a_steer_on_its_way_at_the_takeover_reaches_the_run_once(
    queue: Queue,
) -> None:
    turn, held = await _guided(queue, 'again')
    taken, go = asyncio.Event(), asyncio.Event()
    take = RunGuidance.take

    async def slow(source: RunGuidance, *to: UUID) -> object:
        steers = await take(source, *to)
        taken.set()
        await go.wait()
        return steers

    with patch.object(RunGuidance, 'take', slow):
        old = _delegated(queue, turn)
        await asyncio.wait_for(taken.wait(), 10)
    current = _delegated(queue, await _taken_over(queue, turn))
    go.set()
    await asyncio.sleep(3)
    assert await _heard(queue, held) == ['again']
    with pytest.raises(RunCancelledError):
        await old
    await _reports(queue, held, 'succeeded')
    assert (await current).text == 'Fine.'


async def test_steers_cut_off_on_their_way_all_reach_the_run_in_order(
    queue: Queue,
) -> None:
    turn, held = await _guided(queue, 'again', 'wait', 'again')
    passed = list[str]()

    def dies(_: object, __: object, steer: AgentRunSteerRecord) -> None:
        if steer.agent_run_id == held.run.id:
            passed.append(steer.text)
            if len(passed) == 2:
                raise ConnectionError('this process is dead')

    event.listen(AgentRunSteerRecord, 'before_insert', dies)
    try:
        with pytest.raises(ConnectionError):
            await _delegated(queue, turn)
        current = _delegated(queue, await _taken_over(queue, turn))
        await asyncio.sleep(3)
    finally:
        event.remove(AgentRunSteerRecord, 'before_insert', dies)
    assert await _heard(queue, held) == ['again', 'wait', 'again']
    await _reports(queue, held, 'succeeded')
    assert (await current).text == 'Fine.'


@pytest.mark.parametrize('count', [499, 500])
@pytest.mark.parametrize('service', [False, True])
async def test_sweep_skips_a_busy_chat_before_counting_the_batch(
    queue: Queue,
    count: int,
    *,
    service: bool,
) -> None:
    free = Queue(queue.database)
    await queue.queue_source('job:', keyed=False)
    await free.queue_source('job:', keyed=False)
    now = queue.clock.now()
    earlier = now - timedelta(minutes=2)
    expired = now - timedelta(minutes=1)
    await queue.put(not_before_at=earlier, expires_at=expired, notify_policy='none')
    await free.put(not_before_at=expired, expires_at=expired, notify_policy='none')
    busy = await queue.row()
    assert busy.chat_id is not None
    async with queue.database.transaction() as session:
        await session.execute(
            insert(AgentRunRecord),
            [
                {
                    'id': uuid4(),
                    'chat_id': busy.chat_id,
                    'conversation_id': busy.conversation_id,
                    'agent': busy.agent,
                    'runtime_kind': 'api',
                    'kind': 'job',
                    'workspace_key': uuid4().hex,
                    'prompt': 'go',
                    'notify_policy': 'none',
                    'timeout_s': 60,
                    'created_by': 'job:claims',
                    'not_before_at': earlier,
                    'expires_at': expired,
                    'created_at': earlier,
                    'updated_at': earlier,
                }
                for _ in range(count - 1)
            ],
        )

    worker = queue.service()

    async def sweep() -> None:
        if service:
            await worker.sweep()
        else:
            async with queue.database.transaction() as session:
                await RunRepository(session, queue.guid).sweep(now)

    try:
        async with queue.database.transaction() as blocker:
            await lock_chats(blocker, [busy.chat_id])
            async with asyncio.timeout(10):
                await sweep()
            assert (await free.row()).status == 'failed'
            assert (await queue.row()).status == 'queued'
    finally:
        await sweep()
    async with queue.database.session() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AgentRunRecord)
                .where(
                    AgentRunRecord.chat_id == busy.chat_id,
                    AgentRunRecord.status == 'failed',
                ),
            )
            == count
        )


@pytest.mark.parametrize('source', ['telegram:', 'http:'])
async def test_discussion_work_blocks_takeover_before_first_public_reply(
    queue: Queue,
    source: str,
) -> None:
    await queue.queue_source(source)
    first = await queue.take(source)
    assert first is not None
    await queue.runs.prevent_replay(first.claim)
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).hand_over(first, queue.clock.now())
    second = await queue.take(source)
    assert second is not None
    assert second.blocked
    assert second.saved is None
    with pytest.raises(RunCancelledError):
        await queue.runs.prevent_replay(first.claim)
    await queue.cancel()
