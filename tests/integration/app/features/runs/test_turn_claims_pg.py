"""Once a run is stopped or taken over, nothing its old turn still does is written."""

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.core.exceptions import RunCancelledError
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
    BackgroundTurn,
    BackgroundTurnRepository,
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
    def run(self) -> UUID:
        assert self.execution.run_id is not None
        return self.execution.run_id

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

    async def take_over(self) -> BackgroundTurn:
        """Let the claim lapse, as a schedule's turn, and have another worker take it."""
        await self.put(
            created_by='schedule:scout',
            not_before_at=self.clock.now() - timedelta(days=1),
        )
        while True:
            async with self.database.transaction() as session:
                turns = BackgroundTurnRepository(session, self.guid)
                taken = await turns.claim(self.clock.now(), timedelta(seconds=90))
            if taken is not None and taken.id == self.run:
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
    await turn.runs.finish(turn.run, 'cancelled')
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
    assert (taken.attempt, taken.abandoned) == (2, True)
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
