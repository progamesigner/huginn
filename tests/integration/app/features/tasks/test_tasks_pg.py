"""The life of a task through the product's own container; only the model is scripted."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import cast, override
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import delete, func, select

from app.contracts.auth import ApiClient
from app.contracts.channels import (
    ChannelCapabilities,
    ChannelCapabilitiesContract,
    ChannelNotifierContract,
    InboundCommand,
    InboundMessage,
    SentMessage,
)
from app.contracts.notices import Notice
from app.contracts.runs import (
    LocalRunsContract,
    RunClaim,
    RunOrigin,
    WorkerToolsContract,
)
from app.core.config.registry import HuginnConfig
from app.core.exceptions import ForbiddenAgentError, InvalidRequestError
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.channels.config import ChannelConfig, ChannelConfigList
from app.features.conversations.contracts import ConversationServiceContract
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, InteractionSpec, ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.services import InteractionService
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.runs.contracts import RunServiceContract, ScheduleServiceContract
from app.features.runs.entities import ADMIN, ClaimedAttempt
from app.features.runs.exceptions import ForbiddenRunsError
from app.features.runs.schedules import ScheduleService
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from app.features.tasks.config import TASKS, TasksConfig
from app.features.tasks.contracts import TaskServiceContract
from app.features.tasks.endpoints import cancel, listing
from app.features.tasks.entities import Task, TaskChanges, TaskDraft
from app.features.tasks.exceptions import (
    InvalidTaskError,
    TaskConflictError,
    TaskNotFoundError,
)
from app.features.tasks.handlers import digest_handler, waiting_handler
from app.features.tasks.schemas import TaskView, WaitingView
from app.features.tasks.sources.sqlalchemy import TaskEventRecord, TaskRecord
from app.providers import HuginnProvider
from lib.container import Container
from lib.database import DatabaseContract
from lib.llm import CompletionChunk, CompletionRequest, LLMContract
from lib.router import Response
from lib.temporal import ClockContract
from tests.helpers.background import drain
from tests.helpers.clock import FakeClock
from tests.helpers.replies import RecordingReply
from tests.helpers.settings import app_with, make_settings
from tests.integration.app.features.turns.test_integrated_turns_pg import Model

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

type Step = tuple[str, dict[str, JsonValue]] | str

EXECUTOR = 'box/codex/main'
PARCEL = dict[str, JsonValue](
    action='create',
    title='Watch the parcel',
    goal='Know when the parcel arrives',
    done_when='The parcel is marked delivered',
)
DRAFT = TaskDraft(title='Parcel', goal='Know when it arrives', done_when='Delivered')
CONFIG = {
    'providers': {'p': {'adapter': 'openai', 'api_key': 'x', 'models': ['m']}},
    'defaults': {'model': 'p/m'},
    'runners': {'box': {'token': 'box-token'}},
    'tasks': {'digest': '08:00'},
    'tools': {
        'tasks': {'kind': 'tasks'},
        'schedules': {'kind': 'schedules', 'executors': [EXECUTOR]},
        'runs': {'kind': 'runs', 'executors': [EXECUTOR]},
        'present_options': {'kind': 'present_options'},
    },
    'agents': {
        'scout': {
            'description': 'Scout',
            'instructions': 'Help',
            'tools': ['tasks', 'schedules', 'runs', 'present_options'],
        },
    },
}


def _call(name: str, **arguments: JsonValue) -> Step:
    return name, arguments


class _Channels(ChannelCapabilitiesContract):
    @override
    def capabilities(self, channel: str) -> ChannelCapabilities:
        return ChannelCapabilities(outbox_delivery=True, inline_buttons=True)


class _Scripted(Model):
    """A model whose later steps may depend on what the earlier ones made."""

    def __init__(self) -> None:
        super().__init__()
        self.plan = list[Callable[[], Step] | Step]()

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        step = self.plan.pop(0) if self.plan else 'done'
        self.script = [step() if callable(step) else step]
        async for chunk in super().stream(request):
            yield chunk


class Chat:
    """One person's private chat with the agent."""

    def __init__(self, container: Container, clock: FakeClock) -> None:
        self.container, self.clock = container, clock
        self.account, self.model = uuid4(), _Scripted()
        self.name = str(self.account)
        self.database = container.resolve(DatabaseContract)
        self.tasks = container.resolve(TaskServiceContract)
        self.runs = container.resolve(RunServiceContract)
        interactions = container.resolve(InteractionServiceContract)
        assert isinstance(interactions, InteractionService)
        self.interactions = interactions
        self.sent = list[str]()

    def origin(self, run: RunClaim | None = None) -> RunOrigin:
        return RunOrigin(
            agent='scout',
            actor='person',
            channel='assistant',
            chat=self.name,
            account=self.name,
            run_id=None if run is None else run.run,
            run_claim=run,
        )

    async def say(self, *plan: Callable[[], Step] | Step) -> str:
        """One turn the person started; what its last tool call was told."""
        self.model.plan = list(plan)
        reply = RecordingReply()
        await self.container.resolve(TurnServiceContract).handle(
            TurnRequest(
                channel='assistant',
                chat=self.name,
                policy=RoutingPolicy(agent='scout'),
                prompts=(TurnPrompt(text='hello', actor='person', account=self.name),),
            ),
            reply,
        )
        [run] = reply.runs
        # NOTE: a turn starts with its own claim, and nobody took this one over
        self.person = RunClaim(run=run, number=1)
        return self.told()

    def told(self) -> str:
        return str(self.model.requests[-1].messages[-1].segments)

    def shown(self) -> str:
        return str(self.model.requests[-1])

    async def task(self) -> Task:
        [task] = await self.tasks.page('assistant', self.name)
        return task

    async def make(self, **draft: object) -> Task:
        """An active task the person asked for."""
        await self.say()
        return await self.tasks.create(
            self.origin(self.person),
            DRAFT.model_copy(update=draft),
            suggested=False,
        )

    async def watch(self, task: UUID, **extra: JsonValue) -> str:
        return await self.say(
            (
                'schedules',
                {
                    'action': 'create',
                    'cron': '0 0 * * *',
                    'timezone': 'UTC',
                    'prompt': 'Check the parcel',
                    'task': str(task),
                    **extra,
                },
            ),
        )

    async def wake(self, *plan: Callable[[], Step] | Step) -> int:
        """Let the schedules due by now run; how often the model was asked."""
        self.model.plan = list(plan)
        self.model.requests.clear()
        schedules = self.container.resolve(ScheduleServiceContract)
        assert isinstance(schedules, ScheduleService)
        await schedules.dispatch()
        await drain(self.container)
        return len(self.model.requests)

    async def checked(self) -> list[object]:
        """What the scheduled checks answered; an empty answer is never sent."""
        async with self.database.session() as session:
            bodies = await session.scalars(
                select(EventRecord.body['text'].as_string())
                .join(TriggerScheduleRecord)
                .join(
                    ConversationRecord,
                    ConversationRecord.id == TriggerScheduleRecord.chat_id,
                )
                .where(
                    ConversationRecord.chat_id == self.name,
                    EventRecord.author == 'agent',
                    EventRecord.kind == 'message',
                )
                .order_by(EventRecord.seq),
            )
            return list(bodies)

    async def schedule(self) -> TriggerScheduleRecord:
        async with self.database.session() as session:
            row = await session.scalar(
                select(TriggerScheduleRecord)
                .join(
                    ConversationRecord,
                    ConversationRecord.id == TriggerScheduleRecord.chat_id,
                )
                .where(ConversationRecord.chat_id == self.name),
            )
        assert row is not None
        return row

    async def card(self) -> InteractionRecord:
        """The only card about a task that still waits."""
        async with self.database.session() as session:
            [row] = await session.scalars(
                select(InteractionRecord).where(
                    InteractionRecord.account_id == self.account,
                    InteractionRecord.kind == 'review',
                    InteractionRecord.status == 'pending',
                ),
            )
        return row

    async def press(self, card: UUID, *, approve: bool = True) -> None:
        await self.interactions.resolve(
            card,
            self.account,
            ResponseInput(index=0 if approve else 1),
            channel='assistant',
            chat=self.name,
            via='button',
        )
        self.model.requests.clear()
        from app.features.runs.background import TurnWorker

        worker = self.container.resolve(TurnWorker)
        turn = await worker._claim(True, ('continuation:',))
        assert turn is not None
        assert await worker._answer(turn) is None
        await worker._end(turn, None)

    async def notices(self, code: str) -> list[dict[str, JsonValue]]:
        async with self.database.session() as session:
            rows = await session.scalars(
                select(EventRecord)
                .join(
                    EventConversationRecord,
                    EventConversationRecord.id == EventRecord.conversation_id,
                )
                .join(
                    ConversationRecord,
                    ConversationRecord.id == EventConversationRecord.chat_id,
                )
                .where(
                    ConversationRecord.chat_id == self.name,
                    EventRecord.body['code'].as_string() == code,
                ),
            )
            return [cast(dict[str, JsonValue], row.body) for row in rows]

    async def history(self, task: UUID) -> list[tuple[str, str]]:
        async with self.database.session() as session:
            rows = await session.scalars(
                select(TaskEventRecord)
                .where(TaskEventRecord.task_id == task)
                .order_by(TaskEventRecord.created_at, TaskEventRecord.id),
            )
            return [(row.kind, row.actor) for row in rows]

    async def claim(self) -> ClaimedAttempt:
        claimed = await self.runs.claim('box', [EXECUTOR], 0)
        assert claimed is not None
        return claimed

    async def digest(self, args: str = '', *, private: bool = True) -> Notice:
        identities = MagicMock(spec=IdentityResolutionServiceContract)
        identities.resolve.return_value = LinkedPrincipal(
            user_id=self.account,
            external_identity_id=uuid4(),
            handle='person',
        )
        return await digest_handler(lambda: self.tasks, lambda: identities)(
            InboundCommand(name='digest', args=args),
            InboundMessage(
                id='1',
                event='1',
                kind='telegram',
                channel='assistant',
                chat=self.name,
                user='1',
                text='/digest',
                private=private,
            ),
        )

    async def waiting(self) -> Notice:
        handler = waiting_handler(lambda: self.tasks)
        return await handler(
            InboundCommand(name='waiting', args=''),
            InboundMessage(
                id='1',
                event='1',
                kind='telegram',
                channel='assistant',
                chat=self.name,
                text='/waiting',
            ),
        )


@asynccontextmanager
async def open_chat(
    database_url: str,
    redis_url: str,
    tmp_path: Path,
) -> AsyncGenerator[Chat]:
    path = tmp_path / 'huginn.yaml'
    path.write_text(json.dumps({'version': 2, **CONFIG}))
    clock = FakeClock()
    app = app_with(
        make_settings(
            config_file=path,
            database_url=database_url,
            redis_url=redis_url,
        ),
    )
    container = app.build(HuginnProvider())
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.durable = True
    with (
        container.use(ClockContract, clock),
        container.use(ChannelNotifierContract, notifier),
        container.use(ChannelCapabilitiesContract, _Channels()),
    ):
        here = Chat(container, clock)

        async def notify(
            _channel: str,
            _chat: str,
            text: str,
            *_: object,
            **__: object,
        ) -> SentMessage:
            here.sent.append(text)
            return SentMessage(external_id=uuid4().hex)

        notifier.notify.side_effect = notify
        async with here.database.transaction() as session:
            session.add(
                UserRecord(
                    id=here.account,
                    handle=here.account.hex,
                    display_name='Person',
                    time_zone='Asia/Taipei',
                    created_at=clock.now(),
                    updated_at=clock.now(),
                ),
            )
        with container.use(LLMContract, here.model):
            try:
                yield here
            finally:
                async with here.database.transaction() as session:
                    await session.execute(
                        delete(ConversationRecord).where(
                            ConversationRecord.chat_id == here.name,
                        ),
                    )
                    await session.execute(
                        delete(UserRecord).where(UserRecord.id == here.account),
                    )
                await container.dispose()


@pytest.fixture
async def chat(
    database_url: str,
    redis_url: str,
    tmp_path: Path,
) -> AsyncIterator[Chat]:
    async with open_chat(database_url, redis_url, tmp_path) as here:
        yield here


async def test_a_watch_runs_until_the_task_is_done(chat: Chat) -> None:
    told = await chat.say(('tasks', PARCEL))
    task = await chat.task()
    assert (task.status, task.state) == ('active', 'waiting')
    assert 'give it a schedule' in told
    assert task.until_at == chat.clock.now() + timedelta(days=30)
    await chat.watch(task.id)
    assert (await chat.task()).next_check_at is not None
    under_way = ['waiting.underway', 'waiting.task']
    assert [line.code for line in (await chat.waiting()).lines] == under_way

    chat.clock.advance(timedelta(days=1))
    assert await chat.wake('') == 1
    assert 'The parcel is marked delivered' in chat.shown()
    assert 'This run is a check of the task' in chat.shown()
    assert await chat.checked() == ['']

    chat.clock.advance(timedelta(days=1))
    done = _call('tasks', action='complete', id=str(task.id), summary='It came')
    await chat.wake(done, 'It came')
    assert await chat.checked() == ['', 'It came']
    task = await chat.task()
    assert (task.status, task.summary, task.next_check_at) == ('done', 'It came', None)
    assert task.closed_at == chat.clock.now()
    assert await chat.history(task.id) == [('done', 'agent')]
    assert (await chat.waiting()).lines == ()

    chat.clock.advance(timedelta(days=1))
    assert await chat.wake() == 0
    assert (await chat.schedule()).status == 'completed'
    detail = await chat.tasks.detail('assistant', chat.name, task.id)
    assert [entry.kind for entry in detail.timeline].count('run') == 2


async def test_a_task_out_of_time_closes_once_and_says_so(chat: Chat) -> None:
    task = await chat.make(until_at=chat.clock.now() + timedelta(hours=36))
    await chat.tasks.update(
        chat.origin(chat.person),
        task.id,
        TaskChanges(summary='Still in customs'),
    )
    await chat.watch(task.id)
    chat.clock.advance(timedelta(hours=37))
    await asyncio.gather(chat.tasks.sweep(), chat.tasks.sweep())
    await chat.tasks.sweep()
    assert (await chat.task()).status == 'expired'
    assert await chat.history(task.id) == [('expired', 'system')]
    [notice] = await chat.notices('task.expired')
    assert 'Still in customs' in str(notice['lines'])
    assert await chat.wake() == 0


async def test_only_a_person_starts_a_task_and_a_suggestion_costs_nothing(
    chat: Chat,
) -> None:
    await chat.say(
        (
            'schedules',
            {
                'action': 'create',
                'cron': '0 0 * * *',
                'timezone': 'UTC',
                'prompt': 'Look around',
            },
        ),
    )
    chat.clock.advance(timedelta(days=1))
    # NOTE: the agent claims the person asked for it, and the schedule shows otherwise
    await chat.wake(('tasks', {**PARCEL, 'suggested': False}), '')
    task = await chat.task()
    assert task.status == 'suggested'
    assert (await chat.waiting()).lines[0].code == 'waiting.suggestion'
    assert 'suggested; only an active task gets work' in await chat.watch(task.id)
    told = await chat.say(
        (
            'runs',
            {
                'action': 'create',
                'kind': 'look',
                'prompt': 'Look',
                'task': str(task.id),
            },
        ),
    )
    assert 'suggested; only an active task gets work' in told
    with pytest.raises(TaskConflictError):
        await chat.tasks.complete(chat.origin(chat.person), task.id, 'done')

    card = await chat.card()
    await chat.press(card.id)
    # NOTE: the turn that takes the answer up knows the task and may set up its watch
    assert '"status": "active"' in chat.shown().replace('\\', '')
    assert (await chat.task()).status == 'active'
    assert await chat.history(task.id) == [('accepted', 'user')]
    assert (await chat.waiting()).code == 'waiting.empty'
    with pytest.raises(InteractionRefusedError):
        await chat.press(card.id)


async def test_a_rejected_suggestion_ends_the_task(chat: Chat) -> None:
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    await chat.press((await chat.card()).id, approve=False)
    task = await chat.task()
    assert task.status == 'cancelled'
    assert await chat.history(task.id) == [('cancelled', 'user')]


async def test_a_reworded_suggestion_asks_again_on_a_new_card(chat: Chat) -> None:
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    task, first = await chat.task(), await chat.card()
    await chat.tasks.update(
        chat.origin(chat.person),
        task.id,
        TaskChanges(goal='Know when both parcels arrive'),
    )
    second = await chat.card()
    assert second.id != first.id
    assert 'both parcels' in second.prompt
    with pytest.raises(InteractionRefusedError):
        await chat.press(first.id)


async def test_a_person_confirms_a_task_that_needs_review(chat: Chat) -> None:
    task = await chat.make(completion='review')
    await chat.watch(task.id)
    origin = chat.origin(chat.person)
    assert (await chat.tasks.complete(origin, task.id, 'First')).state == 'review'
    assert (await chat.waiting()).lines[0].code == 'waiting.review'
    stale = await chat.card()
    await chat.tasks.complete(origin, task.id, 'Second')
    card = await chat.card()
    assert card.id != stale.id
    assert 'Second' in card.prompt

    await chat.press(card.id, approve=False)
    assert (await chat.task()).state == 'waiting'
    assert (await chat.schedule()).status == 'active'

    await chat.tasks.complete(origin, task.id, 'Third')
    await chat.press((await chat.card()).id)
    assert (await chat.task()).status == 'done'
    assert (await chat.schedule()).status == 'completed'
    assert await chat.history(task.id) == [('reopened', 'user'), ('done', 'user')]


async def test_an_answer_in_words_replaces_the_card(chat: Chat) -> None:
    task = await chat.make(completion='review')
    with pytest.raises(TaskConflictError):
        await chat.tasks.answer(chat.origin(chat.person), task.id, approved=True)
    await chat.tasks.complete(chat.origin(chat.person), task.id, 'Here')
    card = await chat.card()
    with pytest.raises(InvalidTaskError):
        await chat.tasks.answer(chat.origin(), task.id, approved=True)
    await chat.say(('tasks', {'action': 'accept', 'id': str(task.id)}))
    assert (await chat.task()).status == 'done'
    assert (await chat.interactions.get(card.id)).status == 'cancelled'


async def test_a_card_about_a_task_outlives_the_failed_turn_that_made_it(
    chat: Chat,
) -> None:
    await chat.say()
    run = await chat.container.resolve(LocalRunsContract).start(
        chat.origin(),
        'hello',
        source='chat',
        timeout_s=60,
    )
    task = await chat.tasks.create(chat.origin(run), DRAFT, suggested=True)
    card = await chat.card()
    await chat.container.resolve(LocalRunsContract).finish(run, 'failed')
    assert (await chat.card()).id == card.id
    await chat.press(card.id)
    assert (await chat.task()).id == task.id
    assert (await chat.task()).status == 'active'


async def test_a_card_survives_a_fresh_conversation(chat: Chat) -> None:
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    card = await chat.card()
    await chat.interactions.cancel('assistant', chat.name)
    await chat.container.resolve(ConversationServiceContract).reset(
        'assistant',
        chat.name,
        '',
    )
    await chat.press(card.id)
    assert (await chat.task()).status == 'active'
    assert len(chat.model.requests) == 1


async def test_without_a_person_only_the_summary_changes(chat: Chat) -> None:
    task = await chat.make()
    alone = chat.origin()
    changed = await chat.tasks.update(alone, task.id, TaskChanges(summary='At sea'))
    assert changed.summary == 'At sea'
    for changes in (
        TaskChanges(goal='Buy another one'),
        TaskChanges(completion='auto'),
        TaskChanges(until_at=chat.clock.now() + timedelta(days=90)),
    ):
        with pytest.raises(InvalidTaskError):
            await chat.tasks.update(alone, task.id, changes)


async def test_an_end_stays_within_half_a_year_of_the_start(chat: Chat) -> None:
    now = chat.clock.now()
    for until_at in (now, now + timedelta(days=180, seconds=1)):
        with pytest.raises(InvalidTaskError):
            await chat.make(until_at=until_at)
    task = await chat.make(until_at=now + timedelta(days=180), completion='review')
    chat.clock.advance(timedelta(days=100))
    origin = chat.origin(chat.person)
    with pytest.raises(InvalidTaskError):
        await chat.tasks.update(
            origin,
            task.id,
            TaskChanges(until_at=now + timedelta(days=181)),
        )
    await chat.tasks.complete(origin, task.id, 'Here')
    sooner = now + timedelta(days=120)
    await chat.tasks.update(origin, task.id, TaskChanges(until_at=sooner))
    assert (await chat.card()).expires_at == sooner


async def test_a_run_of_a_task_leaves_the_chat_free(chat: Chat) -> None:
    task = await chat.make()
    await chat.watch(task.id, executor=EXECUTOR, kind='check')
    chat.clock.advance(timedelta(days=1))
    assert await chat.wake() == 0
    claimed = await chat.claim()
    assert claimed.run.notify == 'failure'
    prompt = cast(dict[str, JsonValue], claimed.run.payload)['prompt']
    assert isinstance(prompt, str)
    assert prompt.startswith('The task of this run')
    assert 'Check the parcel' in prompt
    assert (await chat.task()).state == 'working'

    await chat.say('Still here')
    assert 'Your open tasks in this chat' in chat.shown()
    lent = chat.container.resolve(WorkerToolsContract)
    told = await lent.call(
        chat.origin(RunClaim(run=claimed.run.id, number=claimed.run.claim)),
        'tasks',
        {'action': 'update', 'id': str(task.id), 'summary': 'On the truck'},
    )
    assert 'On the truck' in told

    await chat.tasks.cancel(chat.origin(chat.person), task.id, 'No longer needed')
    assert (await chat.runs.get(ADMIN, claimed.run.id)).run.status == 'cancelled'


async def test_a_question_about_a_task_waits_for_the_person(chat: Chat) -> None:
    task = await chat.make()
    await chat.watch(task.id)
    chat.clock.advance(timedelta(days=1))
    ask = _call(
        'present_options',
        prompt='Which\ndoor?',
        choices=[{'label': 'Front', 'value': 'f'}],
    )
    await chat.wake(ask, '')
    assert (await chat.task()).state == 'needs_you'
    line, *_ = (await chat.waiting()).lines
    assert (line.code, line.params['text']) == ('waiting.question', 'Which door?')
    await chat.tasks.cancel(chat.origin(chat.person), task.id, '')
    assert (await chat.waiting()).code == 'waiting.empty'


async def test_a_sensitive_question_waits_without_its_words(chat: Chat) -> None:
    spec = InteractionSpec(
        kind='options',
        prompt='Which clinic?',
        choices=(Choice(label='North', value='n'),),
        free_text=False,
        sensitive=True,
    )
    await chat.interactions.create('assistant', chat.name, spec)
    [line] = (await chat.waiting()).lines
    assert (line.code, line.params['text']) == ('waiting.question', '…')
    [item] = await chat.tasks.waiting('assistant', chat.name)
    assert item.text == ''


async def test_a_press_and_a_cancel_agree_on_one_ending(chat: Chat) -> None:
    for _ in range(5):
        task = await chat.make(title=uuid4().hex, completion='review')
        await chat.tasks.complete(chat.origin(chat.person), task.id, 'Here')
        card = await chat.card()
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                chat.interactions.resolve(
                    card.id,
                    chat.account,
                    ResponseInput(index=0),
                    channel='assistant',
                    chat=chat.name,
                    via='button',
                ),
                chat.tasks.cancel(chat.origin(chat.person), task.id, ''),
                return_exceptions=True,
            )
        [refused] = [item for item in results if isinstance(item, Exception)]
        assert isinstance(refused, InteractionRefusedError | TaskConflictError)
        assert len(await chat.history(task.id)) == 1


async def test_a_check_that_starts_as_its_task_ends_leaves_nothing_behind(
    chat: Chat,
) -> None:
    schedules = chat.container.resolve(ScheduleServiceContract)
    for _ in range(5):
        task = await chat.make(title=uuid4().hex)
        await chat.watch(task.id, executor=EXECUTOR, kind='check')
        chat.clock.advance(timedelta(days=1))
        async with asyncio.timeout(10):
            await asyncio.gather(
                schedules.dispatch(),
                chat.tasks.cancel(chat.origin(chat.person), task.id, ''),
            )
        assert await chat.wake() == 0
        async with chat.database.session() as session:
            runs = await session.scalars(
                select(AgentRunRecord.status).where(
                    AgentRunRecord.task_id == task.id,
                    AgentRunRecord.runtime_kind == 'runner',
                ),
            )
            assert set(runs) <= {'cancelled'}
            left = await session.scalar(
                select(func.count())
                .select_from(TriggerScheduleRecord)
                .where(
                    TriggerScheduleRecord.task_id == task.id,
                    TriggerScheduleRecord.status == 'active',
                ),
            )
        assert left == 0


async def test_an_edited_check_stays_with_its_task_and_ends_with_it(
    chat: Chat,
) -> None:
    task = await chat.make()
    await chat.watch(task.id)
    row = await chat.schedule()
    edit = _call(
        'schedules',
        action='update',
        id=str(row.id),
        cron='0 6 * * *',
        timezone='UTC',
        prompt='Check it early',
    )
    await chat.say(edit)
    edited = await chat.schedule()
    assert (edited.id, edited.prompt) == (row.id, 'Check it early')
    assert edited.task_id == task.id
    await chat.tasks.cancel(chat.origin(chat.person), task.id, '')
    # NOTE: saving over the check of a closed task must not wake it again
    assert 'only an active task gets work' in await chat.say(edit)
    assert (await chat.schedule()).status == 'completed'


async def test_a_task_stays_in_its_chat(chat: Chat) -> None:
    task = await chat.make()
    stranger = chat.origin().model_copy(update={'chat': 'elsewhere-' + uuid4().hex})
    with pytest.raises(TaskNotFoundError):
        await chat.tasks.detail('assistant', stranger.chat, task.id)
    with pytest.raises(TaskNotFoundError):
        await chat.tasks.cancel(stranger, task.id, '')
    assert await chat.tasks.page('assistant', stranger.chat) == ()


async def test_a_repeated_call_of_one_run_makes_one_task(chat: Chat) -> None:
    await chat.make()
    again = await chat.tasks.create(
        chat.origin(chat.person),
        DRAFT,
        suggested=False,
    )
    assert again.id == (await chat.task()).id


async def test_the_digest_comes_once_each_morning_of_the_person(chat: Chat) -> None:
    # NOTE: the clock starts at midnight UTC, which is 08:00 in Asia/Taipei
    await chat.say()
    await chat.tasks.sweep()
    assert await chat.notices('waiting.digest') == []
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    await asyncio.gather(chat.tasks.sweep(), chat.tasks.sweep())
    chat.clock.advance(timedelta(minutes=30))
    await chat.tasks.sweep()
    [digest] = await chat.notices('waiting.digest')
    assert 'Watch the parcel' in str(digest['lines'])
    chat.clock.advance(timedelta(hours=1))
    await chat.tasks.sweep()
    chat.clock.advance(timedelta(hours=22))
    await chat.tasks.sweep()
    assert len(await chat.notices('waiting.digest')) == 1
    chat.clock.advance(timedelta(minutes=40))
    await chat.tasks.sweep()
    assert len(await chat.notices('waiting.digest')) == 2


async def _digests(chat: Chat) -> int:
    await chat.tasks.sweep()
    return len(await chat.notices('waiting.digest'))


async def test_the_person_decides_when_the_digest_comes(chat: Chat) -> None:
    # NOTE: the clock starts at midnight UTC, which is 08:00 in Asia/Taipei
    now = await chat.digest()
    assert now.params == {'at': '08:00', 'time_zone': 'Asia/Taipei'}
    assert (await chat.digest('9:30')).params['at'] == '09:30'
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    assert await _digests(chat) == 0
    chat.clock.advance(timedelta(minutes=90))
    assert await _digests(chat) == 1

    assert (await chat.digest('off')).code == 'command.digest_off'
    # NOTE: a task of no known account waits in the same chat
    origin = chat.origin(chat.person).model_copy(update={'account': None})
    draft = DRAFT.model_copy(update={'title': 'Nobody'})
    await chat.tasks.create(origin, draft, suggested=True)
    chat.clock.advance(timedelta(days=1))
    assert await _digests(chat) == 1

    told = await chat.say(('tasks', {'action': 'digest', 'digest_at': '09:00'}))
    assert '09:00 Asia/Taipei' in told
    assert (await chat.digest()).params['at'] == '09:00'
    assert await _digests(chat) == 2


async def test_a_refused_digest_time_changes_nothing(chat: Chat) -> None:
    for wrong in ('24:00', '8', 'soon', '08:00 UTC'):
        assert (await chat.digest(wrong)).code == 'command.digest_invalid'
    in_group = await chat.digest('off', private=False)
    assert in_group.code == 'command.private_identity'
    assert (await chat.digest()).params['at'] == '08:00'


async def test_a_digest_due_just_before_midnight_is_not_lost(chat: Chat) -> None:
    await chat.digest('23:59')
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    chat.clock.advance(timedelta(hours=16, minutes=5))
    assert await _digests(chat) == 1
    chat.clock.advance(timedelta(minutes=20))
    assert await _digests(chat) == 1


async def test_a_person_can_have_a_digest_where_the_config_sets_none(
    chat: Chat,
) -> None:
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    unset = HuginnConfig({TASKS.key: TasksConfig()})
    with patch.object(chat.tasks, 'config', unset):
        assert (await chat.digest()).code == 'command.digest_off'
        assert await _digests(chat) == 0
        await chat.digest('08:00')
        assert await _digests(chat) == 1


async def test_two_people_of_a_chat_each_keep_their_own_time(chat: Chat) -> None:
    other = uuid4()
    async with chat.database.transaction() as session:
        session.add(
            UserRecord(
                id=other,
                handle=other.hex,
                display_name='Other',
                time_zone='Asia/Taipei',
                created_at=chat.clock.now(),
                updated_at=chat.clock.now(),
            ),
        )
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    origin = chat.origin(chat.person).model_copy(update={'account': str(other)})
    draft = DRAFT.model_copy(update={'title': 'Theirs'})
    await chat.tasks.create(origin, draft, suggested=True)
    await chat.digest('off')
    await chat.tasks.set_digest(other, '09:00')
    assert await _digests(chat) == 0
    chat.clock.advance(timedelta(hours=1))
    assert await _digests(chat) == 1


async def test_an_ending_task_waits_only_in_its_last_two_days(chat: Chat) -> None:
    await chat.make(until_at=chat.clock.now() + timedelta(days=3))
    assert (await chat.waiting()).code == 'waiting.empty'
    chat.clock.advance(timedelta(days=1))
    assert (await chat.waiting()).lines[0].code == 'waiting.expiring'


async def test_tasks_over_http_keep_to_the_target_of_the_key(chat: Chat) -> None:
    for title in ('One', 'Two', 'Three'):
        await chat.make(title=title)
    await chat.say(('tasks', {**PARCEL, 'suggested': True}))
    key = ApiClient(
        key='k',
        agents=frozenset({'scout'}),
        run_executors=frozenset(),
    )
    channel = ChannelConfig(kind='telegram')
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'assistant': channel})},
    )

    get = partial(
        listing,
        tasks=chat.tasks,
        config=config,
        response=Response(),
        channel='assistant',
    )
    here = partial(get, key, chat=chat.name)

    titles = list[str]()
    cursor = None
    while True:
        page = await here(limit=3, cursor=cursor)
        for item in page.data:
            assert isinstance(item, TaskView)
            titles.append(item.title)
        if (cursor := page.next_cursor) is None:
            break
    assert sorted(titles) == ['One', 'Three', 'Two', 'Watch the parcel']
    assert len((await here(status=['active'])).data) == 3
    [item] = (await here(view='waiting')).data
    assert isinstance(item, WaitingView)
    assert (item.reason, item.text) == ('suggestion', 'Watch the parcel')
    stranger = ApiClient('k', frozenset({'x'}), run_executors='*')
    with pytest.raises(ForbiddenRunsError):
        await get(ApiClient(key='k', agents=key.agents), chat=chat.name)
    with pytest.raises(ForbiddenAgentError):
        await here(agent='other')
    with pytest.raises(InvalidRequestError):
        await get(key)
    assert (await get(stranger, chat=chat.name)).data == []

    end = partial(cancel, tasks=chat.tasks, config=config)
    task = (await chat.tasks.page('assistant', chat.name, statuses=('active',)))[0]
    for refused, client in (
        (ForbiddenRunsError, ApiClient(key='k', agents=key.agents)),
        (TaskNotFoundError, stranger),
    ):
        with pytest.raises(refused):
            await end(task.id, client)
    with pytest.raises(TaskNotFoundError):
        await end(uuid4(), key)
    assert (await chat.tasks.get(task.id)).status == 'active'
    # NOTE: a client that did not hear the answer may ask again
    for _ in range(2):
        assert (await end(task.id, key)).status == 'cancelled'
    with pytest.raises(TaskConflictError):
        await chat.tasks.complete(chat.origin(chat.person), task.id, 'Here')


async def test_deleting_the_chat_removes_its_tasks(chat: Chat) -> None:
    task = await chat.make()
    await chat.watch(task.id)
    async with chat.database.transaction() as session:
        await session.execute(
            delete(ConversationRecord).where(ConversationRecord.chat_id == chat.name),
        )
    async with chat.database.session() as session:
        assert await session.get(TaskRecord, task.id) is None
        assert not await session.scalar(
            select(func.count())
            .select_from(AgentRunRecord)
            .where(AgentRunRecord.task_id == task.id),
        )


async def test_cancelling_a_task_stops_the_check_a_schedule_queued(chat: Chat) -> None:
    task = await chat.make()
    await chat.watch(task.id)
    chat.clock.advance(timedelta(days=1))
    await chat.container.resolve(ScheduleServiceContract).dispatch()
    await chat.tasks.cancel(chat.origin(chat.person), task.id, 'No longer needed')
    assert await chat.wake() == 0
    async with chat.database.session() as session:
        [status] = await session.scalars(
            select(AgentRunRecord.status).where(
                AgentRunRecord.task_id == task.id,
                AgentRunRecord.created_by == 'schedule:scout',
            ),
        )
    assert status == 'cancelled'
