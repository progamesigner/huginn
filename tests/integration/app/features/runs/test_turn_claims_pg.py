"""Once a run is stopped or taken over, nothing its old turn still does is written."""

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update

from app.contracts.runs import TURN_LEASE, QueuedTurn, RunClaim, RunOrigin
from app.core.config.registry import HuginnConfig
from app.core.exceptions import RunCancelledError
from app.features.agents.contracts import RunGuidance
from app.features.agents.entities import (
    RoutingPolicy,
    TranscriptExecution,
    TurnPrompt,
    TurnRequest,
    TurnScope,
)
from app.features.agents.services import _turn_scope
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction, InteractionSpec
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.runs.entities import ADMIN, RunSpec, ScheduleSpec
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import (
    TurnRepository,
)
from app.features.runs.repositories.schedules import ScheduleRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from app.features.tasks.entities import TaskChanges, TaskDraft
from app.features.tasks.services import TaskService
from app.features.tasks.sources.sqlalchemy import TaskRecord
from app.features.tools.interactions.tool import AskUserParams, AskUserTool
from app.features.triggers.callbacks import (
    CallbackParams,
    CallbackService,
    CallbackToolConfig,
    CreateCallbackTool,
)
from app.features.triggers.sources.sqlalchemy import TriggerCallbackRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.llm import ToolCallSegment, ToolResultSegment
from lib.temporal import ClockManager
from tests.helpers.logging import make_logger
from tests.integration.app.features.conversations.test_transcript_store_pg import _store

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_CALL = ToolCallSegment(id='c1', name='send', arguments='{}')
_RESULT = ToolResultSegment(tool_call_id='c1', content='sent')


class Turn:
    """One turn of a chat, and what its tools may do while it runs."""

    def __init__(self, database: DatabaseManager) -> None:
        self.database, self.chat = database, uuid4().hex
        self.guid, self.clock = GUIDManager(), ClockManager()
        self.runs = LocalRuns(database, self.guid, self.clock)
        self.store = _store(database)
        self.started = list[TranscriptExecution]()
        self.opened = list[UUID]()

    @property
    def execution(self) -> TranscriptExecution:
        return self.started[-1]

    @property
    def claim(self) -> RunClaim:
        assert self.execution.claim is not None
        return self.execution.claim

    @property
    def run(self) -> UUID:
        return self.claim.run

    @property
    def request(self) -> TurnRequest:
        return TurnRequest(
            channel='claims',
            chat=self.chat,
            policy=RoutingPolicy(agent='scout'),
            prompts=(TurnPrompt(text='go', actor='u'),),
        )

    @property
    def scope(self) -> TurnScope:
        """What the turn's own tools are built with."""
        request = self.request.model_copy(update={'execution': self.execution})
        return _turn_scope(request, 'scout', logger=make_logger())

    @property
    def origin(self) -> RunOrigin:
        return self.scope.run_origin()

    async def start(self) -> None:
        started = await self.store.start(
            self.request,
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='u',
                channel='claims',
                chat=self.chat,
            ),
            timeout_s=60,
            runs=self.runs,
        )
        self.started.append(started)

    async def inside(self, parent: RunClaim) -> TranscriptExecution:
        """A turn that answers for `parent`, as a trigger with a run per delivery has."""
        origin = self.origin.model_copy(
            update={
                'conversation_id': None,
                'run_id': parent.run,
                'run_claim': parent,
            },
        )
        return await self.store.start(
            self.request.model_copy(update={'parent': parent}),
            'scout',
            origin=origin,
            timeout_s=60,
            runs=self.runs,
        )

    async def cancel(self) -> None:
        async with self.database.transaction() as session:
            runs = RunRepository(session, self.guid)
            await runs.cancel(ADMIN, self.run, self.clock.now())

    async def call(self) -> None:
        await self.store.tool_events(self.execution, 'scout', (_CALL,), None, ())

    async def result(self) -> None:
        await self.store.tool_events(
            self.execution,
            'scout',
            (_CALL,),
            (_RESULT,),
            ((),),
        )

    async def answer(self) -> None:
        await self.store.output(self.execution, 'scout', 'Done.')

    async def queue(self) -> None:
        async with self.database.transaction() as session:
            await RunRepository(session, self.guid).create(
                RunSpec(
                    kind='work',
                    executors=(f'claims/codex/{self.chat}',),
                    payload={'prompt': 'go'},
                    origin=('claims', self.chat),
                    origin_scope=self.origin,
                ),
                'agent:scout',
                None,
                self.clock.now(),
            )

    async def schedule(self) -> None:
        now = self.clock.now()
        scope = ADMIN.model_copy(
            update={'creator': 'agent:scout', 'channel': 'claims', 'chat': self.chat},
        )
        spec = ScheduleSpec(
            rrule='FREQ=DAILY',
            timezone='UTC',
            kind='turn',
            prompt='check',
            origin_scope=self.origin,
        )
        async with self.database.transaction() as session:
            schedules = ScheduleRepository(session, self.guid)
            await schedules.save(scope, spec, now + timedelta(days=1), None, now)

    async def callback(self) -> None:
        await CreateCallbackTool(
            CallbackService(self.database, self.guid, self.clock),
            self.clock,
            CallbackToolConfig(kind='create_callback'),
            self.scope,
        ).run(CallbackParams())

    async def card(self) -> None:
        cards = MagicMock(spec=InteractionServiceContract)
        cards.create = AsyncMock(side_effect=self._saved)
        await AskUserTool(cards, self.scope).run(AskUserParams(question='Which one?'))

    async def _saved(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec,
        **_: object,
    ) -> tuple[Interaction, bool]:
        now = self.clock.now()
        async with self.database.transaction() as session:
            card, _cancelled = await InteractionRepository(
                session,
                self.guid,
                InteractionAnchorService(self.guid, self.clock),
            ).create(channel, chat, spec, now, now + timedelta(minutes=1))
        return card, True

    @property
    def tasks(self) -> TaskService:
        return TaskService(
            self.database,
            self.guid,
            self.clock,
            HuginnConfig(sections={}),
            InteractionAnchorService(self.guid, self.clock),
            MagicMock(),
            MagicMock(),
            lambda: None,
            MagicMock(),
            MagicMock(),
        )

    async def task(self) -> None:
        self.opened.append(
            (
                await self.tasks.create(
                    self.origin,
                    TaskDraft(title='Parcel', goal='Get it', done_when='It is here'),
                    suggested=False,
                )
            ).id,
        )

    async def take_over(self) -> QueuedTurn:
        """Let the claim lapse, as a schedule's turn, and have another worker take it."""
        await self.put(
            created_by='schedule:scout',
            not_before_at=self.clock.now() - timedelta(days=1),
        )
        async with asyncio.timeout(20):
            while True:
                async with self.database.transaction() as session:
                    turns = TurnRepository(session, self.guid)
                    taken = await turns.claim(self.clock.now(), sources=('schedule:',))
                if taken is not None and taken.claim.run == self.run:
                    return taken

    async def left(self) -> list[int]:
        """How much there is of all a turn can leave behind in its chat."""
        async with self.database.session() as session:
            chat = await session.scalar(
                select(AgentRunRecord.chat_id).where(AgentRunRecord.id == self.run),
            )
            counts = [await self.written()]
            for record in (
                AgentRunRecord,
                TriggerScheduleRecord,
                TriggerCallbackRecord,
                InteractionRecord,
                TaskRecord,
            ):
                count = await session.scalar(
                    select(func.count()).where(record.chat_id == chat),
                )
                assert count is not None
                counts.append(count)
            return counts

    async def written(self) -> int:
        async with self.database.session() as session:
            count = await session.scalar(
                select(func.count()).where(
                    EventRecord.conversation_id == self.execution.conversation_id,
                ),
            )
            assert count is not None
            return count

    async def put(self, **values: object) -> None:
        async with self.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == self.run)
                .values(**values),
            )


@pytest.fixture
async def turn(database_url: str) -> AsyncIterator[Turn]:
    database = DatabaseManager({None: database_url})
    turn = Turn(database)
    await turn.start()
    yield turn
    await database.dispose()


_WRITES = (Turn.call, Turn.answer)
_WORK = (Turn.queue, Turn.schedule, Turn.callback, Turn.card, Turn.task)


@pytest.mark.parametrize('act', _WRITES + _WORK, ids=lambda act: act.__name__)
async def test_a_stopped_turn_writes_nothing_and_starts_nothing(
    turn: Turn,
    act: Callable[[Turn], Awaitable[None]],
) -> None:
    await act(turn)
    await turn.cancel()
    before = await turn.written()
    with pytest.raises(RunCancelledError):
        await act(turn)
    assert await turn.written() == before


async def test_what_a_call_came_to_is_kept_until_the_stopped_run_ends(
    turn: Turn,
) -> None:
    await turn.call()
    await turn.cancel()
    await turn.result()
    await turn.runs.finish(turn.claim, 'cancelled')
    before = await turn.written()
    with pytest.raises(RunCancelledError):
        await turn.result()
    assert await turn.written() == before


@pytest.mark.parametrize(
    'act',
    [*_WRITES, Turn.result, *_WORK],
    ids=lambda act: act.__name__,
)
async def test_a_worker_that_lost_its_claim_writes_nothing(
    turn: Turn,
    act: Callable[[Turn], Awaitable[None]],
) -> None:
    await act(turn)
    taken = await turn.take_over()
    assert (taken.claim.number, taken.abandoned) == (2, True)
    before = await turn.left()
    with pytest.raises(RunCancelledError):
        await act(turn)
    assert await turn.left() == before


@pytest.mark.parametrize('lost', [Turn.cancel, Turn.take_over])
async def test_a_turn_that_lost_its_run_changes_no_task(
    turn: Turn,
    lost: Callable[[Turn], Awaitable[object]],
) -> None:
    await turn.task()
    [task], origin = turn.opened, turn.origin
    changes = TaskChanges(summary='On its way')
    await turn.tasks.update(origin, task, changes)
    await lost(turn)
    for change in (
        turn.tasks.update(origin, task, changes),
        turn.tasks.complete(origin, task, 'It came'),
        turn.tasks.cancel(origin, task, 'No longer needed'),
    ):
        with pytest.raises(RunCancelledError):
            await change


@pytest.mark.parametrize('seed', range(8))
async def test_nothing_is_left_behind_once_another_worker_has_the_run(
    turn: Turn,
    seed: int,
) -> None:
    chance = random.Random(seed)

    async def goes_on(act: Callable[[Turn], Awaitable[None]]) -> None:
        while True:
            await act(turn)
            await asyncio.sleep(chance.uniform(0, 0.01))

    acts = [*_WRITES, Turn.result, *_WORK]
    chance.shuffle(acts)
    workers = [asyncio.create_task(goes_on(act)) for act in acts]
    await asyncio.sleep(chance.uniform(0, 0.4))
    await turn.take_over()
    at_the_takeover = await turn.left()
    done = await asyncio.wait_for(
        asyncio.gather(*workers, return_exceptions=True),
        20,
    )
    assert [type(error) for error in done] == [RunCancelledError] * len(acts)
    assert await turn.left() == at_the_takeover


@pytest.mark.parametrize('seed', range(8))
async def test_no_call_is_recorded_once_a_stop_has_committed(
    turn: Turn,
    seed: int,
) -> None:
    chance = random.Random(seed)

    async def ignores_the_stop() -> None:
        while True:
            await turn.call()
            await asyncio.sleep(chance.uniform(0, 0.004))

    workers = [asyncio.create_task(ignores_the_stop()) for _ in range(4)]
    await asyncio.sleep(chance.uniform(0, 0.15))
    await turn.cancel()
    at_the_stop = await turn.written()
    done = await asyncio.wait_for(
        asyncio.gather(*workers, return_exceptions=True),
        10,
    )
    assert {type(error) for error in done} == {RunCancelledError}
    assert await turn.written() == at_the_stop


@pytest.mark.parametrize('seed', range(5))
@pytest.mark.parametrize('lose', [Turn.cancel, Turn.take_over])
async def test_turns_inside_a_turn_neither_hold_it_up_nor_outlive_it(
    turn: Turn,
    lose: Callable[[Turn], Awaitable[object]],
    seed: int,
) -> None:
    chance = random.Random(seed)
    inside = [await turn.inside(turn.claim) for _ in range(3)]
    # NOTE: one more a level down, which must notice that the outermost turn is gone
    assert inside[0].claim is not None
    inside.append(await turn.inside(inside[0].claim))
    runs = [child.claim.run for child in inside if child.claim is not None]
    waits, loop = list[float](), asyncio.get_running_loop()
    dead = asyncio.Event()
    sampled = asyncio.Event()

    async def writes(child: TranscriptExecution) -> None:
        while True:
            await turn.store.tool_events(child, 'scout', (_CALL,), None, ())

    async def renews() -> None:
        held = True
        while held and not dead.is_set():
            begun = loop.time()
            held = await turn.runs.hold(turn.claim)
            waits.append(loop.time() - begun)
            if len(waits) >= 3:
                sampled.set()
            await asyncio.sleep(0.01)

    async def saved() -> int:
        async with turn.database.session() as session:
            count = await session.scalar(
                select(func.count()).where(EventRecord.agent_run_id.in_(runs)),
            )
        return count or 0

    renewal = asyncio.create_task(renews())
    children = [asyncio.create_task(writes(child)) for child in inside]
    await asyncio.sleep(chance.uniform(0.5, 1.5))
    await asyncio.wait_for(sampled.wait(), 20)
    assert not [child for child in children if child.done()]
    before = await saved()
    if lose is Turn.take_over:
        # NOTE: only a worker that no longer renews its lease is taken over
        dead.set()
        await renewal
    await lose(turn)
    at_the_loss = await saved()
    done = await asyncio.wait_for(asyncio.gather(*children, return_exceptions=True), 20)
    await asyncio.wait_for(renewal, 20)
    assert [type(error) for error in done] == [RunCancelledError] * len(children)
    assert await saved() == at_the_loss >= before > 0
    assert not await turn.runs.hold(turn.claim)
    # NOTE: a third of the lease, though the children left no pause between their writes
    assert len(waits) > 2
    assert max(waits) < TURN_LEASE.total_seconds() / 3


async def test_a_turn_inside_a_deleted_run_writes_nothing(turn: Turn) -> None:
    child = await turn.inside(turn.claim)
    await turn.store.tool_events(child, 'scout', (_CALL,), None, ())
    async with turn.database.transaction() as session:
        await session.execute(
            delete(AgentRunRecord).where(AgentRunRecord.id == turn.run),
        )
    with pytest.raises(RunCancelledError):
        await turn.store.tool_events(child, 'scout', (_CALL,), None, ())
    assert child.claim is not None
    assert not await turn.runs.hold(child.claim)
    with pytest.raises(RunCancelledError):
        await turn.runs.take_steers(child.claim)


@pytest.mark.parametrize('lose', [Turn.cancel, Turn.take_over])
async def test_a_lost_turn_cannot_renew_or_end_a_child(
    turn: Turn,
    lose: Callable[[Turn], Awaitable[object]],
) -> None:
    child = (await turn.inside(turn.claim)).claim
    assert child is not None
    assert await turn.runs.hold(child)
    await lose(turn)
    async with turn.database.session() as session:
        before = await session.get(AgentRunRecord, child.run)
        assert before is not None
        lease = before.not_before_at
    held = await turn.runs.hold(child)
    await turn.runs.finish(child, 'succeeded')
    async with turn.database.session() as session:
        after = await session.get(AgentRunRecord, child.run)
        assert after is not None
        assert after.not_before_at == lease
        assert after.status == 'running'
        assert after.finished_at is None
    assert not held


async def test_a_worker_cannot_start_a_child_after_takeover(turn: Turn) -> None:
    taken = await turn.take_over()
    with pytest.raises(RunCancelledError):
        await turn.inside(turn.claim)
    child = await turn.inside(taken.claim)
    assert child.claim is not None
    assert await turn.runs.hold(child.claim)


@pytest.mark.parametrize('cancel', [False, True])
async def test_a_current_child_can_finish_even_when_cancelled(
    turn: Turn,
    cancel: bool,
) -> None:
    child = (await turn.inside(turn.claim)).claim
    assert child is not None
    assert await turn.runs.hold(child)
    if cancel:
        async with turn.database.transaction() as session:
            await RunRepository(session, turn.guid).cancel(
                ADMIN,
                child.run,
                turn.clock.now(),
            )
        assert not await turn.runs.hold(child)
    await turn.runs.finish(child, 'cancelled' if cancel else 'succeeded')
    async with turn.database.session() as session:
        ended = await session.get(AgentRunRecord, child.run)
        assert ended is not None
        assert ended.status == ('cancelled' if cancel else 'succeeded')
        assert ended.finished_at is not None


async def test_only_the_new_owner_can_take_a_steer(turn: Turn) -> None:
    old = RunGuidance(turn.runs, turn.claim)
    async with turn.database.transaction() as session:
        await RunRepository(session, turn.guid).steer(
            ADMIN,
            turn.run,
            'go north',
            None,
            turn.clock.now(),
        )
    taken = await turn.take_over()
    current = RunGuidance(turn.runs, taken.claim)
    with pytest.raises(RunCancelledError):
        await old.take()
    assert [steer.text for steer in await current.take()] == ['go north']
    assert not await current.take()


async def test_empty_steer_polls_need_no_transaction_id(turn: Turn) -> None:
    child = (await turn.inside(turn.claim)).claim
    assert child is not None
    async with turn.database.transaction() as session:
        repository = RunRepository(session, turn.guid)
        for claim in (turn.claim, child):
            assert not await repository.take_steers(claim, turn.clock.now())
            assert (
                await session.scalar(select(func.pg_current_xact_id_if_assigned()))
                is None
            )


@pytest.mark.parametrize('lose', [Turn.cancel, Turn.take_over])
async def test_empty_steer_polls_reject_a_lost_claim_and_its_child(
    turn: Turn,
    lose: Callable[[Turn], Awaitable[object]],
) -> None:
    child = (await turn.inside(turn.claim)).claim
    assert child is not None
    old = turn.claim
    await lose(turn)
    for claim in (old, child):
        with pytest.raises(RunCancelledError):
            await turn.runs.take_steers(claim)


@pytest.mark.parametrize('finish', [False, True])
async def test_a_steer_arriving_during_an_empty_poll_is_taken_once_or_reported(
    turn: Turn,
    finish: bool,
) -> None:
    async with turn.database.transaction() as session:
        await RunRepository(session, turn.guid).steer(
            ADMIN,
            turn.run,
            'go south',
            None,
            turn.clock.now(),
        )
        async with asyncio.timeout(3):
            assert not await turn.runs.take_steers(turn.claim)
    if finish:
        await turn.runs.finish(turn.claim, 'succeeded')
        async with turn.database.session() as session:
            detail = await RunRepository(session, turn.guid).detail(ADMIN, turn.run)
            assert detail is not None
            assert [steer.text for steer in detail.unapplied] == ['go south']
        return
    first, second = await asyncio.gather(
        turn.runs.take_steers(turn.claim),
        turn.runs.take_steers(turn.claim),
    )
    assert [steer.text for steer in (*first, *second)] == ['go south']


@pytest.mark.parametrize('loss', ['cancel', 'delete', 'takeover'])
async def test_a_pending_steer_waits_for_the_parent_and_rechecks_its_claim(
    turn: Turn,
    loss: str,
) -> None:
    child = (await turn.inside(turn.claim)).claim
    assert child is not None
    async with turn.database.transaction() as session:
        await RunRepository(session, turn.guid).steer(
            ADMIN,
            child.run,
            'go east',
            None,
            turn.clock.now(),
        )
    async with turn.database.transaction() as reader:
        repository = RunRepository(reader, turn.guid)
        pid = await reader.scalar(select(func.pg_backend_pid()))
        async with turn.database.transaction() as writer:
            parent = AgentRunRecord.id == turn.run
            if loss == 'delete':
                await writer.execute(delete(AgentRunRecord).where(parent))
            elif loss == 'cancel':
                await RunRepository(writer, turn.guid).cancel(
                    ADMIN,
                    turn.run,
                    turn.clock.now(),
                )
            else:
                await writer.execute(
                    update(AgentRunRecord)
                    .where(parent)
                    .values(attempt_count=AgentRunRecord.attempt_count + 1),
                )
            taking = asyncio.create_task(
                repository.take_steers(child, turn.clock.now()),
            )
            async with asyncio.timeout(5):
                while not await writer.scalar(select(func.pg_blocking_pids(pid))):
                    assert not taking.done()
                    await asyncio.sleep(0.01)
        with pytest.raises(RunCancelledError):
            await taking
    async with turn.database.session() as session:
        pending = await RunRepository(session, turn.guid).pending_steers(child.run)
        assert [steer.text for steer in pending] == ['go east']
