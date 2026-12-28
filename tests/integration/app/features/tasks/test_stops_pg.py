"""What a person stops stays stopped, whatever the model, a schedule or a caller does next."""

import asyncio
import random
from collections.abc import AsyncIterator, Coroutine, Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import DEFAULT, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.notices import Notice
from app.contracts.runs import LocalRunsContract, RunClaim, RunOrigin
from app.core.exceptions import RunCancelledError
from app.features.agents.contracts import TranscriptServiceContract
from app.features.agents.entities import CUT_OFF, RoutingPolicy, TurnPrompt, TurnRequest
from app.features.conversations.outbox import OutboxService
from app.features.conversations.providers import EventDraft, EventRepository, lock_chats
from app.features.conversations.repositories.bindings import bind_conversation
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.runs.contracts import ScheduleServiceContract
from app.features.runs.entities import ADMIN, RunSpec, ScheduleSpec
from app.features.runs.exceptions import InvalidRunError
from app.features.runs.handlers import resume_handler
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from app.features.tasks.exceptions import TaskConflictError
from app.features.tasks.sources.sqlalchemy import TaskRecord
from app.features.triggers.callbacks import CallbackService
from app.features.triggers.entities import CallbackSpec
from app.features.triggers.repositories.deliveries import DeliveryRepository
from app.features.triggers.sources.sqlalchemy import TriggerCallbackRecord
from lib.guid import GUIDManager
from tests.integration.app.features.tasks.test_tasks_pg import (
    DRAFT,
    EXECUTOR,
    Chat,
    open_chat,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

LIVE = ('queued', 'running', 'waiting_for_input')


class Person:
    """The person of a chat, who stops and resumes its work."""

    def __init__(self, chat: Chat) -> None:
        self.chat = chat
        self.local = chat.container.resolve(LocalRunsContract)
        self.schedules = chat.container.resolve(ScheduleServiceContract)
        self.callbacks = CallbackService(chat.database, GUIDManager(), chat.clock)

    def message(self, thread_key: str = '') -> InboundMessage:
        id = uuid4().hex
        return InboundMessage(
            id=id,
            event=id,
            kind='telegram',
            channel='assistant',
            chat=self.chat.name,
            user='1',
            text='/cancel',
            command=InboundCommand(name='cancel', args=''),
            thread_key=thread_key,
        )

    async def turn(
        self,
        *,
        account: UUID | None = None,
        thread_key: str = '',
        task: UUID | None = None,
        schedule: UUID | None = None,
    ) -> RunOrigin:
        """A turn that Huginn is answering now."""
        origin = self.chat.origin().model_copy(
            update={
                'account': str(account or self.chat.account),
                'thread_key': thread_key,
                'run_id': None,
            },
        )
        claim = await self.local.start(origin, 'go', source='chat', timeout_s=600)
        if task is not None or schedule is not None:
            await self.put(claim.run, task_id=task, schedule_id=schedule)
        return origin.model_copy(update={'run_id': claim.run, 'run_claim': claim})

    async def private_job(self, job: RunOrigin) -> RunOrigin:
        assert job.run_id is not None
        await self.put(job.run_id, kind='job')
        private = job.model_copy(update={'channel': 'job', 'chat': str(job.run_id)})
        child = await self.local.start(private, 'work', source='chat', timeout_s=600)
        return private.model_copy(update={'run_id': child.run, 'run_claim': child})

    async def put(self, run: UUID, **values: object) -> None:
        async with self.chat.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord).where(AgentRunRecord.id == run).values(**values),
            )

    async def work(self, origin: RunOrigin, **values: object) -> UUID:
        """A runner's run that the turn queued."""
        spec = RunSpec(
            kind='work',
            executors=(EXECUTOR,),
            payload={'prompt': 'Look it up'},
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
        )
        run, _ = await self.chat.runs.create(
            ADMIN,
            spec.model_copy(update=values),
        )
        return run.id

    async def plan(self, origin: RunOrigin, task: UUID | None = None) -> UUID:
        """A daily job the turn made."""
        saved = await self.schedules.save(
            ADMIN.model_copy(
                update={
                    'creator': 'agent:scout',
                    'channel': 'assistant',
                    'chat': self.chat.name,
                },
            ),
            ScheduleSpec(
                rrule='FREQ=DAILY',
                timezone='UTC',
                kind='turn',
                prompt='Morning briefing',
                origin_scope=origin,
                task_id=task,
            ),
        )
        return saved.id

    async def hand_out(self, origin: RunOrigin, *, days: int = 7) -> str:
        issued = await self.callbacks.issue(
            CallbackSpec(
                agent='scout',
                channel=origin.channel,
                chat=origin.chat,
                account=self.chat.account,
                run_claim=origin.run_claim,
                max_uses=5,
                expires_at=self.chat.clock.now() + timedelta(days=days),
            ),
        )
        return issued.token

    async def call(self, token: str) -> UUID | None:
        """The run that a call to the URL queued, if the URL still works."""
        id = uuid4()
        async with self.chat.database.transaction() as session:
            answer = await DeliveryRepository(session).accept_callback(
                id,
                token,
                uuid4(),
                '',
                'It is built',
                self.chat.clock.now(),
            )
        return id if answer == 'accepted' else None

    async def stop(
        self,
        id: UUID | None = None,
        *,
        account: UUID | None = None,
        thread_key: str = '',
    ) -> None:
        await self.chat.tasks.stop(
            self.message(thread_key),
            account or self.chat.account,
            id,
        )

    async def resume(self, args: str = '', *, account: UUID | None = None) -> Notice:
        identities = MagicMock(spec=IdentityResolutionServiceContract)
        identities.resolve.return_value = LinkedPrincipal(
            user_id=account or self.chat.account,
            external_identity_id=uuid4(),
            handle='person',
        )
        return await resume_handler(lambda: self.schedules, lambda: identities)(
            InboundCommand(name='resume', args=args),
            self.message(),
        )

    async def replies(self) -> list[dict[str, JsonValue]]:
        """The bodies of what Huginn itself told the chat."""
        async with self.chat.database.session() as session:
            rows = await session.scalars(
                select(EventRecord.body)
                .join(
                    EventConversationRecord,
                    EventConversationRecord.id == EventRecord.conversation_id,
                )
                .join(
                    ConversationRecord,
                    ConversationRecord.id == EventConversationRecord.chat_id,
                )
                .where(
                    ConversationRecord.chat_id == self.chat.name,
                    EventRecord.kind == 'notice',
                )
                .order_by(EventRecord.created_at, EventRecord.id),
            )
            return [cast('dict[str, JsonValue]', row) for row in rows]

    async def status(self, run: UUID) -> str:
        return (await self.chat.runs.get(ADMIN, run)).run.status

    async def job(self, id: UUID) -> TriggerScheduleRecord:
        async with self.chat.database.session() as session:
            row = await session.get(TriggerScheduleRecord, id)
        assert row is not None
        return row

    async def live(self) -> list[UUID]:
        async with self.chat.database.session() as session:
            rows = await session.scalars(
                select(AgentRunRecord.id)
                .join(
                    ConversationRecord,
                    ConversationRecord.id == AgentRunRecord.chat_id,
                )
                .where(
                    ConversationRecord.chat_id == self.chat.name,
                    AgentRunRecord.status.in_(LIVE),
                ),
            )
            return list(rows)

    async def count(self) -> int:
        """Every run the chat ever had."""
        async with self.chat.database.session() as session:
            return (
                await session.scalar(
                    select(func.count())
                    .select_from(AgentRunRecord)
                    .join(
                        ConversationRecord,
                        ConversationRecord.id == AgentRunRecord.chat_id,
                    )
                    .where(ConversationRecord.chat_id == self.chat.name),
                )
                or 0
            )


@pytest.fixture
async def person(
    database_url: str,
    redis_url: str,
    tmp_path: Path,
) -> AsyncIterator[Person]:
    async with open_chat(database_url, redis_url, tmp_path) as chat:
        yield Person(chat)


def _codes(body: dict[str, JsonValue]) -> list[object]:
    lines = cast(Any, body.get('lines') or [])
    return [body['code'], *(line['code'] for line in lines)]


def _buttons(body: dict[str, JsonValue]) -> list[tuple[object, object]]:
    actions = cast(Any, body['delivery'])['options']['actions']
    return [(action['label'], action['value']) for action in actions]


async def test_a_stop_ends_the_work_and_all_that_would_start_it_again(
    person: Person,
) -> None:
    chat = person.chat
    task = await chat.make()
    turn = await person.turn(task=task.id)
    check = await person.plan(turn, task.id)
    token = await person.hand_out(turn)
    run = await person.work(turn, task_id=task.id)

    await person.stop()

    assert await person.live() == []
    assert (await chat.task()).status == 'cancelled'
    assert (await person.job(check)).status == 'completed'
    assert await person.call(token) is None
    [reply] = await person.replies()
    assert _codes(reply) == ['command.runs_cancelled', 'stop.task']
    assert reply['params'] == {'count': 2}

    # NOTE: a month of schedules, sweeps and callers brings none of it back
    runs = await person.count()
    for _ in range(30):
        chat.clock.advance(timedelta(days=1))
        assert await chat.wake() == 0
        await chat.runs.sweep()
        await chat.tasks.sweep()
        # NOTE: a sweep deletes old turns, so there may be fewer
        assert await person.count() <= runs
        runs = await person.count()
    assert await person.status(run) == 'cancelled'
    with pytest.raises(RunCancelledError):
        await person.plan(turn)


async def test_a_stop_reaches_what_the_task_did_before(person: Person) -> None:
    chat = person.chat
    task = await chat.make()
    earlier = await person.turn(task=task.id)
    token = await person.hand_out(earlier)
    assert earlier.run_id is not None
    assert earlier.run_claim is not None
    await person.local.finish(earlier.run_claim, 'succeeded')

    called = await person.call(token)
    assert called is not None
    await person.stop(called)

    # NOTE: the call came back to the task, so stopping its turn closes the task
    assert (await chat.task()).status == 'cancelled'
    assert await person.call(token) is None


async def test_a_task_that_is_stopped_revokes_the_urls_of_its_ended_runs(
    person: Person,
) -> None:
    task = await person.chat.make()
    earlier = await person.turn(task=task.id)
    token = await person.hand_out(earlier, days=14)
    assert earlier.run_id is not None
    assert earlier.run_claim is not None
    await person.local.finish(earlier.run_claim, 'succeeded')

    person.chat.clock.advance(timedelta(days=9))
    await person.chat.runs.sweep()
    await person.stop(task.id)
    assert await person.call(token) is None
    await person.chat.runs.sweep()
    async with person.chat.database.session() as session:
        assert await session.get(AgentRunRecord, earlier.run_id) is None


async def test_an_approval_cannot_issue_a_callback_after_its_task_stops(
    person: Person,
) -> None:
    task = await person.chat.make()
    earlier = await person.turn(task=task.id)
    assert earlier.run_claim is not None
    await person.local.finish(earlier.run_claim, 'succeeded')
    await person.stop(task.id)
    with pytest.raises(RunCancelledError):
        await person.hand_out(earlier)


@pytest.mark.parametrize('stop_first', [True, False])
@pytest.mark.parametrize('private', [True, False])
async def test_callback_issuance_and_stop_lock_the_same_chat(
    person: Person,
    stop_first: bool,
    private: bool,
) -> None:
    turn = await person.turn()
    if private:
        turn = await person.private_job(turn)
    held, release = asyncio.Event(), asyncio.Event()
    waiting = asyncio.get_running_loop().create_future()

    async def ordered(session: AsyncSession, ids: Iterable[UUID]) -> None:
        if private and not await session.scalar(
            select(ConversationRecord.id).where(
                ConversationRecord.id.in_(tuple(ids)),
                ConversationRecord.channel == 'job',
            ),
        ):
            await lock_chats(session, ids)
            return
        if not held.is_set():
            await lock_chats(session, ids)
            held.set()
            await release.wait()
        else:
            if not waiting.done():
                waiting.set_result(await session.scalar(select(func.pg_backend_pid())))
            await lock_chats(session, ids)

    async def issue() -> str | None:
        if stop_first:
            with pytest.raises(RunCancelledError):
                await person.hand_out(turn)
            return None
        return await person.hand_out(turn)

    issued = None
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        with (
            patch('app.features.tasks.stops.lock_chats', ordered),
            patch('app.features.triggers.repositories.deliveries.lock_chats', ordered),
        ):
            if stop_first:
                group.create_task(person.stop())
            else:
                issued = group.create_task(issue())
            await held.wait()
            if stop_first:
                issued = group.create_task(issue())
            else:
                group.create_task(person.stop())
            pid = await waiting
            async with person.chat.database.session() as observer:
                while not await observer.scalar(
                    text('SELECT cardinality(pg_blocking_pids(:pid)) > 0'),
                    {'pid': pid},
                ):
                    pass
            await person.callbacks.issue(
                CallbackSpec(
                    agent='scout',
                    channel='assistant',
                    chat=uuid4().hex,
                    expires_at=person.chat.clock.now() + timedelta(days=1),
                ),
            )
            release.set()
    assert issued is not None
    token = issued.result()
    if token is not None:
        assert await person.call(token) is None
    async with person.chat.database.session() as session:
        rows = await session.scalars(
            select(TriggerCallbackRecord.revoked_at).where(
                TriggerCallbackRecord.parent_run_id == turn.run_id,
            ),
        )
        revoked = list(rows)
        assert len(revoked) == int(not stop_first)
        assert all(value is not None for value in revoked)


async def test_a_call_after_a_fresh_conversation_goes_to_the_new_one(
    person: Person,
) -> None:
    turn = await person.turn()
    token = await person.hand_out(turn)
    assert turn.run_id is not None
    assert turn.run_claim is not None
    await person.local.finish(turn.run_claim, 'succeeded')
    async with person.chat.database.transaction() as session:
        await session.execute(
            update(EventConversationRecord)
            .where(
                EventConversationRecord.id
                == select(AgentRunRecord.conversation_id)
                .where(AgentRunRecord.id == turn.run_id)
                .scalar_subquery(),
            )
            .values(ended_at=person.chat.clock.now()),
        )

    called = await person.call(token)
    assert called is not None
    async with person.chat.database.session() as session:
        rows = await session.execute(
            select(EventConversationRecord.ended_at, AgentRunRecord.parent_run_id)
            .join(
                AgentRunRecord,
                AgentRunRecord.conversation_id == EventConversationRecord.id,
            )
            .where(AgentRunRecord.id == called),
        )
        assert rows.one() == (None, None)


async def test_a_schedule_without_a_task_waits_for_its_person(person: Person) -> None:
    chat = person.chat
    maker = await person.turn()
    job = await person.plan(maker)
    other = await person.plan(maker)
    assert maker.run_id is not None
    assert maker.run_claim is not None
    await person.local.finish(maker.run_claim, 'succeeded')
    chat.clock.advance(timedelta(days=1, minutes=1))
    turn = await person.turn(schedule=job)

    await person.stop()
    assert turn.run_id is not None
    assert await person.status(turn.run_id) == 'cancelled'
    assert turn.run_claim is not None
    await person.local.finish(turn.run_claim, 'cancelled')
    [reply] = await person.replies()
    assert _codes(reply) == ['command.run_cancelled', 'stop.paused']
    assert _buttons(reply) == [('▶ Morning briefing', f'/resume {job}')]
    assert (await person.job(job)).next_run_at is None
    assert (await person.job(other)).status == 'active'

    # NOTE: a model may edit the job, but only its person starts it again
    scope = ADMIN.model_copy(
        update={'creator': 'agent:scout', 'channel': 'assistant', 'chat': chat.name},
    )
    await person.schedules.delete(scope, other)
    [listed] = await person.schedules.for_conversation(scope)
    assert (listed.status, listed.next_run) == ('paused', None)
    edited = await person.schedules.save(
        scope,
        ScheduleSpec(
            rrule='FREQ=DAILY',
            timezone='UTC',
            kind='turn',
            prompt='Evening briefing',
            origin_scope=chat.origin(),
        ),
        job,
    )
    assert (edited.status, edited.next_run) == ('paused', None)
    chat.clock.advance(timedelta(days=3))
    assert await chat.wake() == 0

    assert (await person.resume('the briefing')).code == 'command.invalid_schedule_id'
    assert (await person.resume(str(uuid4()))).code == 'command.schedule_not_paused'
    assert (await person.resume(str(job), account=uuid4())).code == (
        'command.schedule_not_paused'
    )
    assert (await person.job(job)).status == 'paused'
    resumed = await person.resume(str(job))
    assert resumed.code == 'command.schedule_resumed'
    assert resumed.params['job'] == 'Evening briefing'
    due = (await person.job(job)).next_run_at
    assert due is not None
    assert timedelta(0) < due - chat.clock.now() <= timedelta(days=1)
    # NOTE: a second press changes nothing
    assert (await person.resume(str(job))).code == 'command.schedule_not_paused'
    assert (await person.job(job)).next_run_at == due
    chat.clock.advance(due - chat.clock.now() + timedelta(seconds=1))
    assert await chat.wake('Here it is') == 1


async def test_a_schedule_with_no_run_left_ends_when_it_is_resumed(
    person: Person,
) -> None:
    turn = await person.turn()
    job = await person.plan(turn)
    async with person.chat.database.transaction() as session:
        await session.execute(
            update(TriggerScheduleRecord)
            .where(TriggerScheduleRecord.id == job)
            .values(status='paused', next_run_at=None, rrule='FREQ=DAILY;COUNT=2'),
        )
    person.chat.clock.advance(timedelta(days=9))
    assert (await person.resume()).code == 'command.schedule_over'
    assert (await person.job(job)).status == 'completed'
    assert (await person.resume()).code == 'command.nothing_paused'


async def test_a_stop_leaves_what_belongs_to_someone_else(person: Person) -> None:
    chat, stranger = person.chat, uuid4()
    task = await chat.make()
    turn = await person.turn(task=task.id)
    check = await person.plan(turn, task.id)
    job = await person.plan(turn)
    assert turn.run_id is not None
    await person.put(turn.run_id, schedule_id=job)

    await person.stop(account=stranger)

    # NOTE: anyone in the chat may stop a run, as before; what it works for goes on
    assert await person.live() == []
    assert (await chat.task()).status == 'active'
    assert (await person.job(check)).status == 'active'
    assert (await person.job(job)).status == 'active'
    [reply] = await person.replies()
    assert _codes(reply) == ['command.run_cancelled', 'stop.others']
    assert _buttons(reply) == []

    await person.stop(task.id, account=stranger)
    assert (await chat.task()).status == 'active'


async def test_a_stop_keeps_to_its_topic_and_an_id_to_its_work(person: Person) -> None:
    here = await person.turn(thread_key='1')
    other = await person.turn(thread_key='2')
    outside = await person.turn()
    assert here.run_id is not None
    assert other.run_id is not None
    assert outside.run_id is not None

    await person.stop(thread_key='1')
    assert set(await person.live()) == {other.run_id, outside.run_id}
    child = await person.work(other)
    beside = await person.work(outside)
    called = await person.call(await person.hand_out(other))
    assert called is not None
    await person.stop(other.run_id)
    assert set(await person.live()) == {outside.run_id, beside}
    assert await person.status(child) == 'cancelled'
    await person.stop(uuid4())
    assert set(await person.live()) == {outside.run_id, beside}


async def test_a_stop_reaches_a_whole_page_of_runs_and_more(person: Person) -> None:
    turn = await person.turn()
    for _ in range(105):
        await person.work(turn)
    await person.stop()
    assert await person.live() == []
    [reply] = await person.replies()
    assert reply['params'] == {'count': 106}


async def test_an_idle_stop_offers_the_tasks_that_are_active(person: Person) -> None:
    chat = person.chat
    task = await chat.make(title='Watch the parcel')
    await person.stop()
    [reply] = await person.replies()
    assert _codes(reply) == ['stop.active', 'waiting.task']
    assert _buttons(reply) == [('✕ Watch the parcel', f'/cancel {task.id}')]
    assert (await chat.task()).status == 'active'

    await person.stop(task.id)
    assert (await chat.task()).status == 'cancelled'
    assert _codes((await person.replies())[1]) == ['stop.task']
    await person.stop(task.id)
    assert _codes((await person.replies())[2]) == ['command.nothing_running']


async def test_a_crash_during_a_stop_leaves_all_of_it_or_nothing(
    person: Person,
) -> None:
    chat = person.chat
    task = await chat.make()
    turn = await person.turn(task=task.id)
    check = await person.plan(turn, task.id)
    token = await person.hand_out(turn)

    broken = RuntimeError('the process died')
    with (
        patch.object(OutboxService, 'write', side_effect=broken),
        pytest.raises(RuntimeError),
    ):
        await person.stop()
    assert await person.live() == [turn.run_id]
    assert (await chat.task()).status == 'active'
    assert (await person.job(check)).status == 'active'
    assert await person.call(token) is not None
    assert await person.replies() == []


async def test_a_stopped_turn_names_what_it_may_have_done(person: Person) -> None:
    turn = await person.turn()
    run = turn.run_id
    assert run is not None
    assert turn.run_claim is not None

    def tool(kind: str, call: str, **body: JsonValue) -> EventDraft:
        return EventDraft(
            kind=kind,
            author='agent',
            agent='scout',
            agent_run_id=run,
            body={'call_id': call, **body},
        )

    async with person.chat.database.transaction() as session:
        conversation = await session.scalar(
            select(AgentRunRecord.conversation_id).where(AgentRunRecord.id == run),
        )
        assert conversation is not None
        await EventRepository(
            session,
            GUIDManager(),
            person.chat.clock.now(),
        ).append(
            conversation,
            [
                tool('tool_call', 'a', name='read_page', arguments='{}'),
                tool('tool_result', 'a', name='read_page', result='Hello'),
                tool('tool_call', 'b', name='send_mail', arguments='{}'),
                tool('tool_result', 'b', name='send_mail', result=CUT_OFF),
                tool('tool_call', 'c', name='book_table', arguments='{}'),
            ],
        )

    await person.stop()
    assert _codes((await person.replies())[-1]) == ['command.run_cancelled']
    await person.local.finish(turn.run_claim, 'cancelled')
    told = (await person.replies())[-1]
    assert (told['code'], told['params']) == (
        'actions_unknown',
        {'tools': 'send_mail, book_table'},
    )
    # NOTE: neither a second end nor a sweep says it twice
    await person.local.finish(turn.run_claim, 'cancelled')
    person.chat.clock.advance(timedelta(minutes=5))
    await person.chat.runs.sweep()
    assert len(await person.replies()) == 2


async def test_a_runner_at_work_may_have_done_something(person: Person) -> None:
    turn = await person.turn()
    await person.work(turn)
    await person.stop()
    assert 'stop.remote' not in _codes((await person.replies())[-1])

    run = await person.work(await person.turn())
    # NOTE: another test may have left a run that comes first
    while (await person.chat.claim()).run.id != run:
        pass
    await person.stop()
    assert 'stop.remote' in _codes((await person.replies())[-1])


async def test_whatever_races_a_stop_is_refused_or_stopped_with_it(
    person: Person,
) -> None:
    """Each writer commits before the stop, which then ends its work, or is refused."""
    chat, rng = person.chat, random.Random(24)
    for _ in range(12):
        task = await chat.make(title=uuid4().hex)
        turn = await person.turn(task=task.id)
        assert turn.run_id is not None
        token = await person.hand_out(turn)
        due = await person.plan(turn, task.id)
        async with chat.database.transaction() as session:
            await session.execute(
                update(TriggerScheduleRecord)
                .where(TriggerScheduleRecord.id == due)
                .values(next_run_at=chat.clock.now()),
            )

        async def later(act: Coroutine[object, object, object]) -> object:
            await asyncio.sleep(rng.random() * 0.02)
            return await act

        async with asyncio.timeout(20):
            handed, *results = await asyncio.gather(
                *map(
                    later,
                    (
                        person.hand_out(turn),
                        person.work(turn, task_id=task.id),
                        person.plan(turn, task.id),
                        chat.tasks.create(turn, DRAFT, suggested=True),
                        person.call(token),
                        person.schedules.dispatch(),
                        person.stop(),
                    ),
                ),
                return_exceptions=True,
            )
        for result in (handed, *results):
            if isinstance(result, BaseException):
                assert isinstance(
                    result,
                    InvalidRunError | RunCancelledError | TaskConflictError,
                ), result
        assert await person.live() == []
        assert await person.call(token) is None
        if isinstance(handed, str):
            assert await person.call(handed) is None
        async with chat.database.session() as session:
            jobs = await session.scalars(
                select(TriggerScheduleRecord.status).where(
                    TriggerScheduleRecord.task_id == task.id,
                ),
            )
            assert set(jobs) <= {'completed'}
            assert (
                await session.scalar(
                    select(TaskRecord.status).where(TaskRecord.id == task.id),
                )
                == 'cancelled'
            )


@pytest.mark.parametrize('stop_first', [True, False])
async def test_stop_on_either_side_of_runner_finish(
    person: Person,
    stop_first: bool,
) -> None:
    chat = person.chat
    source = await person.work(chat.origin(), notify='finish')
    held = await chat.claim()
    assert held.run.id == source
    if stop_first:
        await person.stop()
    await chat.runs.report(held.attempt.id, held.token, 'succeeded', output='done')
    if not stop_first:
        [child] = await person.live()
        assert await person.status(child) == 'queued'
        await person.stop()
        assert await person.status(child) == 'cancelled'
    await chat.runs.report(held.attempt.id, held.token, 'succeeded', output='done')
    assert await person.live() == []
    assert not chat.model.requests
    assert not await chat.notices('run_finished_with_summary')


async def test_runner_result_is_delivered_by_one_worker_after_handover(
    person: Person,
) -> None:
    from app.features.runs.background import TurnWorker

    chat = person.chat
    source = await person.work(chat.origin(), notify='finish')
    held = await chat.claim()
    assert held.run.id == source
    await chat.runs.report(held.attempt.id, held.token, 'succeeded', output='done')
    [child] = await person.live()
    worker = chat.container.resolve(TurnWorker)
    first = await worker._claim(True, ('continuation:assistant',))
    assert first is not None
    assert first.claim.run == child
    assert await worker._answer(first) is None
    await worker._hand_over(first)
    second = await worker._claim(True, ('continuation:assistant',))
    assert second is not None
    assert second.claim.run == child
    assert second.saved is not None
    await worker._end(second, await worker._answer(second))
    await worker._end(first, 'stale')
    assert await person.status(child) == 'succeeded'
    assert len(chat.model.requests) == 1
    async with chat.database.session() as session:
        rows = await session.scalars(
            select(EventRecord).where(
                EventRecord.agent_run_id == child,
                EventRecord.kind == 'message',
                EventRecord.author == 'agent',
            ),
        )
        assert rows.one().conversation_id == held.run.conversation_id


async def test_runner_failure_and_notice_commit_together(person: Person) -> None:
    chat = person.chat
    source = await person.work(chat.origin(), notify='finish', max_attempts=1)
    held = await chat.claim()
    assert held.run.id == source

    async def report() -> None:
        await chat.runs.report(held.attempt.id, held.token, 'failed', error='offline')

    with (
        patch.object(
            type(chat.runs),
            '_write_notice',
            side_effect=RuntimeError('offline'),
        ),
        pytest.raises(RuntimeError, match='offline'),
    ):
        await report()
    assert await person.status(source) == 'running'
    assert not await chat.notices('run_failed')
    await report()
    await report()
    assert await person.status(source) == 'failed'
    assert len(await chat.notices('run_failed')) == 1
    async with chat.database.session() as session:
        rows = await session.scalars(
            select(EventMessageRecord)
            .join(EventRecord, EventRecord.id == EventMessageRecord.event_id)
            .where(EventRecord.kind == 'notice', EventRecord.agent_run_id == source),
        )
        assert rows.one().status == 'pending'


@pytest.mark.parametrize('close_first', [False, True])
@pytest.mark.parametrize('approval', [False, True])
async def test_task_cancellation_on_either_side_of_card_answer(
    person: Person,
    close_first: bool,
    approval: bool,
) -> None:
    from app.features.interactions.entities import (
        ActionProposal,
        InteractionSpec,
        ResponseInput,
    )
    from app.features.interactions.exceptions import InteractionRefusedError

    chat = person.chat
    task = await chat.make()
    origin = await person.turn(task=task.id)
    assert origin.run_claim is not None
    spec = (
        ActionProposal(
            agent='scout',
            account=chat.account,
            run_claim=origin.run_claim,
            prompt='Publish?',
            payload={'item': 3},
            tool_call=True,
        )
        if approval
        else InteractionSpec(
            kind='ask_user',
            agent='scout',
            account=chat.account,
            run_claim=origin.run_claim,
            prompt='Title?',
        )
    )
    card, _ = await chat.interactions.create('assistant', chat.name, spec)
    assert card.task_id == task.id
    await person.local.finish(origin.run_claim, 'succeeded')

    async def answer() -> None:
        await chat.interactions.resolve(
            card.id,
            chat.account,
            ResponseInput(index=0) if approval else ResponseInput(text='Draft'),
            channel='assistant',
            chat=chat.name,
            via='button',
        )

    if close_first:
        await chat.tasks.close(task.id)
        with pytest.raises(InteractionRefusedError):
            await answer()
    else:
        await answer()
        [child] = await person.live()
        assert await person.status(child) == 'queued'
        await chat.tasks.close(task.id)
        assert await person.status(child) == 'cancelled'
    assert await person.live() == []
    if close_first:
        assert (await chat.interactions.get(card.id)).status == 'cancelled'
    elif approval:
        assert (await chat.interactions.get(card.id)).status == 'expired'


@pytest.mark.parametrize('stop_task', [False, True])
async def test_stopping_work_revokes_its_private_job_callback(
    person: Person,
    stop_task: bool,
) -> None:
    task = await person.chat.make() if stop_task else None
    job = await person.turn(task=task.id if task else None)
    token = await person.hand_out(await person.private_job(job))
    other = await person.hand_out(await person.turn(thread_key='other'))

    await person.stop(task.id if task else job.run_id)

    assert await person.call(token) is None
    assert await person.call(other) is not None


@pytest.mark.parametrize('stop_task', [False, True])
@pytest.mark.parametrize('finished', [True, False])
async def test_stop_reaches_runner_and_callback_in_a_private_job(
    person: Person,
    stop_task: bool,
    finished: bool,
) -> None:
    task = await person.chat.make() if stop_task else None
    job = await person.turn(task=task.id if task else None)
    private = await person.private_job(job)
    runner = await person.work(private)
    token = await person.hand_out(private)
    queued = await person.call(token)
    assert queued is not None
    called = await person.call(token)
    assert called is not None
    await person.put(called, status='running', attempt_count=1)
    async with person.chat.database.session() as session:
        row = await session.get(AgentRunRecord, called)
        assert row is not None
        claim = RunClaim(run=called, number=row.claim)
    followup = await person.hand_out(
        private.model_copy(update={'run_id': called, 'run_claim': claim}),
    )

    if finished:
        await person.put(
            called,
            status='succeeded',
            finished_at=person.chat.clock.now(),
        )
        later = await person.call(followup)
        assert later is not None
        called = later
    await person.stop(task.id if task else job.run_id)

    assert await person.status(runner) == 'cancelled'
    assert await person.status(queued) == 'cancelled'
    assert await person.status(called) == 'cancelled'
    assert await person.call(followup) is None


async def test_stop_racing_a_private_callback_leaves_no_queued_turn(
    person: Person,
) -> None:
    job = await person.turn()
    token = await person.hand_out(await person.private_job(job))
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        call = group.create_task(person.call(token))
        group.create_task(person.stop(job.run_id))
    if (run := call.result()) is not None:
        assert await person.status(run) == 'cancelled'
    assert await person.call(token) is None


async def test_a_finished_nested_job_still_leads_to_its_private_work(
    person: Person,
) -> None:
    job = await person.turn()
    private = await person.private_job(job)
    nested = await person.turn()
    assert nested.run_id is not None
    await person.put(nested.run_id, parent_run_id=private.run_id)
    runner = await person.work(await person.private_job(nested))
    await person.put(
        nested.run_id,
        status='succeeded',
        finished_at=person.chat.clock.now(),
    )
    await person.stop(job.run_id)
    assert await person.status(runner) == 'cancelled'


async def test_stop_reaches_a_job_started_inside_a_private_callback(
    person: Person,
) -> None:
    job = await person.turn()
    private = await person.private_job(job)
    called = await person.call(await person.hand_out(private))
    assert called is not None
    await person.put(called, status='running', attempt_count=1)
    nested = await person.local.start(private, 'nested', source='job', timeout_s=600)
    await person.put(nested.run, parent_run_id=called, parent_claim=None)
    inside = private.model_copy(update={'run_id': nested.run, 'run_claim': nested})
    runner = await person.work(await person.private_job(inside))

    await person.stop(job.run_id)

    assert await person.status(nested.run) == 'cancelled'
    assert await person.status(runner) == 'cancelled'


async def test_private_transcript_locks_the_job_chat_before_binding(
    person: Person,
) -> None:
    job = await person.turn()
    assert job.run_id is not None
    await person.private_job(job)
    request = TurnRequest(
        channel='job',
        chat=str(job.run_id),
        parent=job.run_claim,
        policy=RoutingPolicy(agent='scout'),
        prompts=(TurnPrompt(actor='person', text='work'),),
    )
    origin = job.model_copy(
        update={
            'channel': request.channel,
            'chat': request.chat,
            'run_id': None,
            'run_claim': None,
        },
    )
    store = person.chat.container.resolve(TranscriptServiceContract)

    async def observe(*args: object, **kwargs: object) -> object:
        async with person.chat.database.transaction() as session:
            unlocked = await session.scalar(
                select(ConversationRecord.id)
                .where(
                    ConversationRecord.id
                    == select(AgentRunRecord.chat_id)
                    .where(AgentRunRecord.id == job.run_id)
                    .scalar_subquery(),
                )
                .with_for_update(skip_locked=True),
            )
            assert unlocked is None
        return DEFAULT

    with patch(
        'app.features.conversations.services.bind_conversation',
        wraps=bind_conversation,
        side_effect=observe,
    ):
        await store.start(
            request,
            'scout',
            origin=origin,
            timeout_s=600,
            runs=person.local,
        )
