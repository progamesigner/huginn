from collections.abc import Callable, Collection
from contextlib import nullcontext, suppress
from datetime import datetime, time, timedelta
from typing import override
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ChannelCapabilitiesContract, InboundMessage
from app.contracts.notices import Notice
from app.contracts.runs import RunOrigin
from app.core.claims import acting_claim
from app.core.config.registry import HuginnConfig
from app.core.history import resolve_time_zone
from app.core.localization import config_localization_defaults
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import (
    DeliveryRepository,
    EventDraft,
    EventRepository,
    OutboxService,
    bind_conversation,
    check_claim,
    lock_chats,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.interactions.entities import TaskReview
from app.features.interactions.providers import InteractionRepository
from app.features.notices.providers import notice_body
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import ADMIN, TURN, Run
from app.features.runs.exceptions import RunConflictError, RunNotFoundError
from lib.database import DatabaseContract
from lib.guid import GUIDContract, parse_guid
from lib.observability import Logger
from lib.temporal import ClockContract

from .briefs import task_brief
from .config import TASKS
from .contracts import TaskServiceContract
from .entities import (
    DEFAULT_LIFE,
    MAX_LIFE,
    Digest,
    Task,
    TaskActor,
    TaskChanges,
    TaskDetail,
    TaskDraft,
    TaskEnding,
    TaskStatus,
    WaitingItem,
)
from .exceptions import InvalidTaskError, TaskConflictError, TaskNotFoundError
from .notices import DIGEST, Stop, stop_notice, waiting_notice
from .repositories import OPEN, TaskRepository
from .sources.sqlalchemy import TaskRecord
from .stops import Owner, StopRepository

# NOTE: a process that was down at the set time still sends the digest within this
_DIGEST_WINDOW = timedelta(hours=1)
_PERSON_ONLY = (
    'Only a turn that a person started may do this. Ask them first; the turn that takes'
    ' up their answer may.'
)


def _check_end(until_at: datetime, created_at: datetime, now: datetime) -> None:
    if not now < until_at <= created_at + MAX_LIFE:
        raise InvalidTaskError(
            f'until_at must be in the future and at most {MAX_LIFE.days} days after'
            f' the task was created ({created_at.isoformat()}).',
        )


class TaskService(TaskServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        anchors: InteractionAnchorServiceContract,
        identities: IdentityResolutionServiceContract,
        runs: Callable[[], RunServiceContract],
        channels: Callable[[], ChannelCapabilitiesContract | None],
        logger: Logger,
        outbox: OutboxService,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.anchors = anchors
        self.identities = identities
        self.runs = runs
        self.channels = channels
        self.logger = logger
        self.outbox = outbox

    @override
    async def create(
        self,
        origin: RunOrigin,
        draft: TaskDraft,
        *,
        suggested: bool,
    ) -> Task:
        now = self.clock.now()
        until_at = draft.until_at or now + DEFAULT_LIFE
        _check_end(until_at, now, now)
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            chat_id = await self._lock_chat(session, origin)
            await check_claim(session, acting_claim(origin), 'work')
            suggested = suggested or not await tasks.attended(origin.run_id)
            record, created = await tasks.create(
                chat_id,
                origin,
                draft,
                'suggested' if suggested else 'active',
                until_at,
                now,
            )
            if created and suggested:
                await self._ask(session, origin, record, now)
            return await self._read(tasks, record.id, now)

    @override
    async def update(self, origin: RunOrigin, id: UUID, changes: TaskChanges) -> Task:
        now = self.clock.now()
        values = changes.model_dump(exclude_none=True)
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            record = await self._open(session, origin, id)
            if values.keys() - {'summary'} and not await tasks.attended(origin.run_id):
                raise InvalidTaskError(_PERSON_ONLY)
            if changes.until_at is not None:
                _check_end(changes.until_at, record.created_at, now)
                await tasks.extend_reviews(id, changes.until_at)
                await tasks.record(
                    id,
                    'extended',
                    'user',
                    now,
                    account=parse_guid(origin.account),
                    detail={'until_at': changes.until_at.isoformat()},
                )
            for name, value in values.items():
                setattr(record, name, value)
            record.updated_at = now
            if record.status == 'suggested' and values.keys() - {'summary'}:
                await self._ask(session, origin, record, now)
            return await self._read(tasks, id, now)

    @override
    async def complete(self, origin: RunOrigin, id: UUID, summary: str) -> Task:
        now = self.clock.now()
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            record = await self._open(session, origin, id)
            if record.status == 'suggested':
                raise TaskConflictError('The person has not accepted this task yet.')
            record.summary, record.updated_at = summary, now
            if record.completion == 'review':
                await self._ask(session, origin, record, now)
            else:
                await self._close(session, record, 'done', 'agent', now)
            return await self._read(tasks, id, now)

    @override
    async def answer(self, origin: RunOrigin, id: UUID, *, approved: bool) -> Task:
        now = self.clock.now()
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            record = await self._open(session, origin, id)
            if not await tasks.attended(origin.run_id):
                raise InvalidTaskError(_PERSON_ONLY)
            if not await tasks.pending_cards(id) and record.status == 'active':
                raise TaskConflictError('Nothing about this task waits for an answer.')
            await self._settle(session, record, parse_guid(origin.account), approved)
            await self._withdraw(session, id, now)
            return await self._read(tasks, id, now)

    @override
    async def cancel(self, origin: RunOrigin, id: UUID, reason: str) -> Task:
        now = self.clock.now()
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            record = await self._open(session, origin, id)
            attended = await tasks.attended(origin.run_id)
            await self._close(
                session,
                record,
                'cancelled',
                'user' if attended else 'agent',
                now,
                account=parse_guid(origin.account) if attended else None,
                detail={'reason': reason},
            )
            running = await tasks.background_runs(id)
            stopped = await self._cancel(
                session,
                [run for run in running if run != origin.run_id],
            )
            task = await self._read(tasks, id, now)
        await self._stopped(stopped)
        return task

    @override
    async def get(self, id: UUID) -> Task:
        async with self.database.session() as session:
            return await self._read(
                TaskRepository(session, self.guid),
                id,
                self.clock.now(),
            )

    @override
    async def close(self, id: UUID, account: UUID | None = None) -> Task:
        now = self.clock.now()
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            task = await self._read(tasks, id, now)
            chat_id = await StopRepository(session).lock(task.channel, task.chat)
            task = await self._read(tasks, id, now)
            if chat_id is None or task.status == 'cancelled':
                return task
            if task.status not in OPEN:
                raise TaskConflictError(f'This task is already {task.status}.')
            owner = Owner(account=account, everyone=True)
            stop = await self._stop(session, chat_id, (), (id,), owner, now)
            task = await self._read(tasks, id, now)
        await self._stopped(stop.runs)
        return task

    @override
    async def stop(
        self,
        message: InboundMessage,
        account: UUID | None,
        id: UUID | None = None,
    ) -> None:
        now = self.clock.now()
        async with self.database.transaction() as session:
            stops = StopRepository(session)
            chat_id = await stops.lock(message.channel, message.chat)
            if message.command is not None and message.callback_query_id is None:
                if chat_id is None:
                    chat_id = await self.anchors.prepare(
                        session,
                        message.channel,
                        message.chat,
                    )
                    await lock_chats(session, [chat_id])
                receipt = await DeliveryRepository(session, self.guid).lookup(
                    message.channel,
                    message.chat,
                    message.id,
                )
                if receipt is not None and receipt.direction == 'in':
                    return
            stop = Stop()
            if chat_id is not None:
                runs = (
                    await stops.topic(chat_id, message.thread_key)
                    if id is None
                    else await stops.named(chat_id, id)
                )
                tasks = (
                    (id,) if id is not None and await stops.task(chat_id, id) else ()
                )
                if runs or tasks:
                    stop = await self._stop(
                        session,
                        chat_id,
                        runs,
                        tasks,
                        Owner(account),
                        now,
                    )
            active = (
                [
                    task
                    for task in await TaskRepository(session, self.guid).page(
                        now,
                        channel=message.channel,
                        chat=message.chat,
                        statuses=('active',),
                    )
                    if task.thread_key == message.thread_key
                    and task.account_id in (None, account)
                ]
                if id is None and not stop.runs
                else ()
            )
            notice, options = stop_notice(stop, active)
            # NOTE: stored with the stop, so a crash cannot lose the way back to a schedule
            await self.outbox.write(
                session,
                message.channel,
                message.chat,
                notice,
                options,
                source=message,
            )
        await self._stopped(stop.runs)

    async def _stop(
        self,
        session: AsyncSession,
        chat_id: UUID,
        runs: Collection[UUID],
        tasks: Collection[UUID],
        owner: Owner,
        now: datetime,
    ) -> Stop:
        """End the work with all that would start it again; the chat is locked."""
        stops = StopRepository(session)
        work = await stops.gather(chat_id, runs, tasks, owner)
        await stops.lock_conversations(work.runs)
        sources = await stops.sources(work.runs)
        closed = []
        for id in work.tasks:
            record = await TaskRepository(session, self.guid).locked(id)
            if record is None or record.status not in OPEN:
                continue
            closed.append(record.title)
            await self._close(
                session,
                record,
                'cancelled',
                'user',
                now,
                account=owner.account,
            )
        paused, others = await stops.pause(chat_id, sources, owner, now)
        await stops.revoke(work.chats, sources, work.tasks, now)
        waiting = await stops.waiting(work.runs)
        cancelled = await self._cancel(session, work.runs)
        return Stop(
            runs=cancelled,
            dropped={run.id: waiting[run.id] for run in cancelled if run.id in waiting},
            tasks=tuple(closed),
            paused=tuple(paused),
            others=others or work.others,
        )

    async def _cancel(
        self,
        session: AsyncSession,
        runs: Collection[UUID],
    ) -> tuple[Run, ...]:
        stopped = []
        for run in runs:
            # NOTE: one may have ended between the look and the lock
            with suppress(RunConflictError, RunNotFoundError):
                stopped.append(await self.runs().stop(session, ADMIN, run))
        return tuple(stopped)

    async def _stopped(self, runs: Collection[Run]) -> None:
        for run in runs:
            try:
                await self.runs().stopped(run)
            except Exception:
                self.logger.exception('Could not close the stream of run %s', run.id)

    @override
    async def settle(
        self,
        session: AsyncSession,
        task: UUID,
        account: UUID,
        *,
        approved: bool,
    ) -> None:
        record = await TaskRepository(session, self.guid).locked(task)
        # NOTE: closing a task cancels its card, so an answered card has an open task
        if record is None or record.status not in OPEN:
            raise TaskConflictError('This task is already closed.')
        await self._settle(session, record, account, approved)

    @override
    async def detail(self, channel: str, chat: str, id: UUID) -> TaskDetail:
        async with self.database.session() as session:
            tasks = TaskRepository(session, self.guid)
            task = await tasks.get(id, self.clock.now())
            if task is None or (task.channel, task.chat) != (channel, chat):
                raise TaskNotFoundError(f'Task {id} does not exist in this chat.')
            return TaskDetail(task=task, timeline=await tasks.timeline(id))

    @override
    async def page(
        self,
        channel: str,
        chat: str | None,
        *,
        agents: Collection[str] | None = None,
        statuses: Collection[TaskStatus] = (),
        before: tuple[datetime, UUID] | None = None,
        limit: int = 20,
    ) -> tuple[Task, ...]:
        async with self.database.session() as session:
            return await TaskRepository(session, self.guid).page(
                self.clock.now(),
                channel=channel,
                chat=chat,
                agents=agents,
                statuses=statuses,
                before=before,
                limit=limit,
            )

    @override
    async def waiting(self, channel: str, chat: str) -> tuple[WaitingItem, ...]:
        async with self.database.session() as session:
            return await TaskRepository(session, self.guid).waiting(
                channel,
                chat,
                self.clock.now(),
            )

    @override
    async def brief(
        self,
        run: UUID,
        transaction: AsyncSession | None = None,
    ) -> str | None:
        now = self.clock.now()
        reading = nullcontext(transaction) if transaction else self.database.session()
        async with reading as session:
            tasks = TaskRepository(session, self.guid)
            work = await tasks.assignment(run)
            if work is None:
                return None
            task = None if work.task is None else await tasks.get(work.task, now)
            # NOTE: a run beside the chat gets its own task only, not the chat's others
            others = (
                await tasks.page(
                    now,
                    channel=work.channel,
                    chat=work.chat,
                    agents=(work.agent,),
                    statuses=OPEN,
                )
                if work.kind == TURN
                else ()
            )
        return task_brief(
            task,
            [item for item in others if item.id != work.task],
            check=work.schedule is not None,
        )

    @override
    async def sweep(self) -> None:
        async with self.database.session() as session:
            overdue = await TaskRepository(session, self.guid).overdue(self.clock.now())
        for id, chat_id in overdue:
            # NOTE: one at a time, so that a task that cannot be closed holds up no other
            try:
                await self._expire(id, chat_id)
            except Exception:
                self.logger.exception('Could not close the overdue task %s', id)
        await self._send_digests()

    async def _expire(self, id: UUID, chat_id: UUID) -> None:
        now = self.clock.now()
        async with self.database.transaction() as session:
            await lock_chats(session, [chat_id])
            record = await TaskRepository(session, self.guid).locked(id)
            if record is None or record.status not in OPEN or record.until_at > now:
                return
            # NOTE: a suggestion nobody took up ends as quietly as its card
            if record.status == 'active':
                await self._notify(
                    session,
                    chat_id,
                    Notice(
                        code='task.expired',
                        params={'title': record.title},
                        lines=(
                            Notice(
                                code='task.summary',
                                params={'summary': record.summary},
                            ),
                        )
                        if record.summary
                        else (),
                    ),
                    record.account_id,
                    now,
                    thread_key=record.thread_key,
                )
            await self._close(session, record, 'expired', 'system', now)

    @override
    async def digest(self, account: UUID | None) -> Digest:
        default = self.config.section(TASKS).digest
        async with self.database.session() as session:
            at = await TaskRepository(session, self.guid).digest(account, default)
        return Digest(at=at, time_zone=(await self._zone(account)).key)

    @override
    async def set_digest(self, account: UUID, at: str | None) -> Digest:
        async with self.database.transaction() as session:
            tasks = TaskRepository(session, self.guid)
            await tasks.set_digest(account, at, self.clock.now())
        return Digest(at=at, time_zone=(await self._zone(account)).key)

    async def _zone(self, account: UUID | None) -> ZoneInfo:
        user = None if account is None else await self.identities.find_by_id(account)
        default = config_localization_defaults(self.config)[1]
        return resolve_time_zone(user.time_zone if user else None, default)

    async def _send_digests(self) -> None:
        channels = self.channels()
        if channels is None:
            return
        now = self.clock.now()
        default = self.config.section(TASKS).digest
        async with self.database.session() as session:
            digests = await TaskRepository(session, self.guid).digests(now, default)
        for chat_id, channel, chat, account, at in digests:
            try:
                if not channels.capabilities(channel).outbox_delivery:
                    continue
                local = now.astimezone(await self._zone(account))
                due = datetime.combine(
                    local.date(),
                    time.fromisoformat(at),
                    local.tzinfo,
                )
                # NOTE: just after midnight, the last digest was due the day before
                if due > now:
                    due -= timedelta(days=1)
                if now < due + _DIGEST_WINDOW:
                    await self._send_digest(chat_id, channel, chat, account, due, now)
            except Exception:
                self.logger.exception('Could not send the digest of chat %s', chat_id)

    async def _send_digest(
        self,
        chat_id: UUID,
        channel: str,
        chat: str,
        account: UUID | None,
        due: datetime,
        now: datetime,
    ) -> None:
        async with self.database.transaction() as session:
            await lock_chats(session, [chat_id])
            tasks = TaskRepository(session, self.guid)
            # NOTE: under the lock, so a second worker finds the digest of the first
            if await tasks.noticed(chat_id, DIGEST, due):
                return
            items = await tasks.waiting(channel, chat, now)
            if items:
                await self._notify(
                    session,
                    chat_id,
                    waiting_notice(DIGEST, items),
                    account,
                    now,
                )

    async def _lock_chat(self, session: AsyncSession, origin: RunOrigin) -> UUID:
        chat_id = await self.anchors.prepare(session, origin.channel, origin.chat)
        await lock_chats(session, [chat_id])
        return chat_id

    async def _open(
        self,
        session: AsyncSession,
        origin: RunOrigin,
        id: UUID,
    ) -> TaskRecord:
        """The open task of this chat, with the chat locked before it."""
        chat_id = await self._lock_chat(session, origin)
        await check_claim(session, acting_claim(origin), 'work')
        record = await TaskRepository(session, self.guid).locked(id)
        if record is None or record.chat_id != chat_id:
            raise TaskNotFoundError(f'Task {id} does not exist in this chat.')
        if record.status not in OPEN:
            raise TaskConflictError(f'This task is already {record.status}.')
        return record

    async def _read(self, tasks: TaskRepository, id: UUID, now: datetime) -> Task:
        task = await tasks.get(id, now)
        if task is None:
            raise TaskNotFoundError(f'Task {id} does not exist in this chat.')
        return task

    async def _ask(
        self,
        session: AsyncSession,
        origin: RunOrigin,
        record: TaskRecord,
        now: datetime,
    ) -> None:
        """Put the decision about the task on a card, in place of an earlier one."""
        await self._withdraw(session, record.id, now)
        notice = (
            Notice(
                code='task.suggestion',
                params={
                    'title': record.title,
                    'goal': record.goal,
                    'done_when': record.done_when,
                    'expires_at': record.until_at.isoformat(),
                },
            )
            if record.status == 'suggested'
            else Notice(
                code='task.review',
                params={'title': record.title, 'summary': record.summary},
            )
        )
        await InteractionRepository(session, self.guid, self.anchors).create(
            origin.channel,
            origin.chat,
            TaskReview(
                task=record.id,
                notice=notice,
                expires_in_s=max(1, int((record.until_at - now).total_seconds())),
                account=record.account_id,
                agent=record.agent,
                run_claim=acting_claim(origin),
                denied_tools=origin.denied_tools,
                participants=origin.participants,
            ),
            now,
            record.until_at,
            thread_key=origin.thread_key,
        )

    async def _settle(
        self,
        session: AsyncSession,
        record: TaskRecord,
        account: UUID | None,
        approved: bool,
    ) -> None:
        now = self.clock.now()
        if record.status == 'active' and approved:
            await self._close(session, record, 'done', 'user', now, account=account)
        elif record.status == 'suggested' and not approved:
            await self._close(
                session,
                record,
                'cancelled',
                'user',
                now,
                account=account,
            )
        else:
            kind = 'accepted' if approved else 'reopened'
            record.status, record.updated_at = 'active', now
            await TaskRepository(session, self.guid).record(
                record.id,
                kind,
                'user',
                now,
                account=account,
            )

    async def _close(
        self,
        session: AsyncSession,
        record: TaskRecord,
        status: TaskEnding,
        actor: TaskActor,
        now: datetime,
        *,
        account: UUID | None = None,
        detail: dict[str, JsonValue] | None = None,
    ) -> None:
        """End the task with everything that would still start work or ask about it."""
        tasks = TaskRepository(session, self.guid)
        record.status, record.closed_at, record.updated_at = status, now, now
        await tasks.record(
            record.id,
            status,
            actor,
            now,
            account=account,
            detail=detail,
        )
        await tasks.end_schedules(record.id, now)
        # NOTE: a finished task may leave a question behind about what comes next
        await self._withdraw(session, record.id, now, questions=status != 'done')

    async def _withdraw(
        self,
        session: AsyncSession,
        task: UUID,
        now: datetime,
        *,
        questions: bool = False,
    ) -> None:
        cards = InteractionRepository(session, self.guid, self.anchors)
        for card in await TaskRepository(session, self.guid).pending_cards(
            task,
            questions=questions,
        ):
            await cards.cancel_one(card, now)

    async def _notify(
        self,
        session: AsyncSession,
        chat_id: UUID,
        notice: Notice,
        account: UUID | None,
        now: datetime,
        *,
        thread_key: str = '',
    ) -> None:
        conversation = await bind_conversation(
            session,
            self.guid,
            chat_id,
            now,
            thread_key=thread_key,
        )
        await EventRepository(session, self.guid, now).append(
            conversation.id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    body={
                        **notice_body(notice),
                        'non_replay': True,
                        'delivery': {
                            'enabled': True,
                            'recipient': {'account': str(account)} if account else {},
                            'options': {'urgency': 'normal'},
                        },
                    },
                ),
            ],
        )
