from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Text,
    and_,
    column,
    false,
    func,
    or_,
    select,
    table,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.providers import (
    ConversationRecord,
    EventConversationRecord,
    lock_chats,
)
from app.features.runs.entities import TURN
from lib.database import GUID, Timestamp

from .repositories import OPEN
from .sources.sqlalchemy import TaskRecord

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('conversation_id', GUID()),
    column('parent_run_id', GUID()),
    column('parent_claim', BigInteger()),
    column('schedule_id', GUID()),
    column('callback_id', GUID()),
    column('interaction_id', GUID()),
    column('task_id', GUID()),
    column('runtime_kind', Text()),
    column('kind', Text()),
    column('status', Text()),
    schema='public',
)
_SCHEDULE = table(
    'trigger_schedule',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('task_id', GUID()),
    column('status', Text()),
    column('prompt', Text()),
    column('origin_scope', JSONB()),
    column('next_run_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)
_CALLBACK = table(
    'trigger_callback',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('parent_run_id', GUID()),
    column('revoked_at', Timestamp()),
    schema='public',
)
_LIVE = _RUN.c.status.in_(('queued', 'running', 'waiting_for_input'))


@dataclass(frozen=True)
class Owner:
    """Whose tasks and schedules may be ended; those of nobody belong to the chat."""

    account: UUID | None = None
    # NOTE: an API key was checked against the task itself
    everyone: bool = False


@dataclass(frozen=True)
class Work:
    """What one stop ends together."""

    runs: tuple[UUID, ...]
    chats: tuple[UUID, ...]
    tasks: tuple[UUID, ...]
    # NOTE: a task or schedule of someone else goes on
    others: bool


@dataclass(frozen=True)
class Sources:
    """What started the runs, however many runs lie in between."""

    runs: frozenset[UUID]
    schedules: frozenset[UUID]
    callbacks: frozenset[UUID]


class StopRepository:
    """Finds the work of a chat that belongs together, once the chat is locked."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, channel: str, chat: str) -> UUID | None:
        chat_id = await self.session.scalar(
            select(ConversationRecord.id).where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat,
            ),
        )
        if chat_id is not None:
            await lock_chats(self.session, [chat_id])
        return chat_id

    async def waiting(self, runs: Collection[UUID]) -> dict[UUID, int]:
        inputs = table('turn_input', column('run_id', GUID()), schema='public')
        queued = list(
            await self.session.scalars(
                select(_RUN.c.id)
                .where(
                    _RUN.c.id.in_(runs),
                    _RUN.c.status == 'queued',
                    select(inputs.c.run_id)
                    .where(inputs.c.run_id == _RUN.c.id)
                    .exists(),
                )
                .order_by(_RUN.c.id)
                .with_for_update(key_share=True),
            ),
        )
        if not queued:
            return {}
        rows = await self.session.execute(
            select(inputs.c.run_id, func.count())
            .where(inputs.c.run_id.in_(queued))
            .group_by(inputs.c.run_id),
        )
        return {run: count for run, count in rows}

    async def topic(self, chat_id: UUID, thread_key: str) -> set[UUID]:
        """The unfinished runs of the topic."""
        thread = (
            select(EventConversationRecord.thread_key)
            .where(EventConversationRecord.id == _RUN.c.conversation_id)
            .scalar_subquery()
        )
        return await self._runs(
            (chat_id,),
            func.coalesce(thread, '') == thread_key,
        )

    async def named(self, chat_id: UUID, id: UUID) -> set[UUID]:
        return await self._runs((chat_id,), _RUN.c.id == id)

    async def task(self, chat_id: UUID, id: UUID) -> bool:
        return (
            await self.session.scalar(
                select(TaskRecord.id).where(
                    TaskRecord.id == id,
                    TaskRecord.chat_id == chat_id,
                    TaskRecord.status.in_(OPEN),
                ),
            )
            is not None
        )

    async def gather(
        self,
        chat_id: UUID,
        runs: Collection[UUID],
        tasks: Collection[UUID],
        owner: Owner,
    ) -> Work:
        """Everything unfinished that belongs to these runs and tasks, and to each other."""
        known = set[UUID](runs)
        chats = {chat_id}
        while True:
            named = {
                task
                for task in await self.session.scalars(
                    select(_RUN.c.task_id).where(_RUN.c.id.in_(known)),
                )
                if task is not None
            }
            found = (
                await self.session.execute(
                    select(TaskRecord.id, TaskRecord.account_id).where(
                        TaskRecord.id.in_({*named, *tasks}),
                        TaskRecord.chat_id == chat_id,
                        TaskRecord.status.in_(OPEN),
                    ),
                )
            ).all()
            mine = {
                row.id
                for row in found
                if owner.everyone or row.account_id in (None, owner.account)
            }
            # Follow finished jobs too. Their private chats may still have work in flight.
            related = or_(self._family(known), _RUN.c.task_id.in_(mine))
            jobs = select(_RUN.c.id.cast(Text)).where(
                _RUN.c.chat_id.in_(chats),
                _RUN.c.kind == 'job',
                _RUN.c.runtime_kind == 'api',
                related,
            )
            private = (
                set(
                    await self.session.scalars(
                        select(ConversationRecord.id).where(
                            ConversationRecord.channel == 'job',
                            ConversationRecord.chat_id.in_(jobs),
                        ),
                    ),
                )
                - chats
            )
            if private:
                await lock_chats(self.session, private)
                chats.update(private)
                continue
            grown = known | await self._runs(chats, related)
            if grown == known:
                return Work(
                    runs=tuple(sorted(known)),
                    chats=tuple(sorted(chats)),
                    tasks=tuple(sorted(mine)),
                    others=len(mine) < len(found),
                )
            known = grown

    async def lock_conversations(self, runs: Collection[UUID]) -> None:
        """Lock the segments of the runs, which come before the runs themselves."""
        await self.session.scalars(
            select(EventConversationRecord.id)
            .where(
                EventConversationRecord.id.in_(
                    select(_RUN.c.conversation_id).where(_RUN.c.id.in_(runs)),
                ),
            )
            .order_by(EventConversationRecord.id)
            .with_for_update(key_share=True),
        )

    async def sources(self, runs: Collection[UUID]) -> Sources:
        columns = (
            _RUN.c.id,
            _RUN.c.parent_run_id,
            _RUN.c.schedule_id,
            _RUN.c.callback_id,
            _RUN.c.interaction_id,
        )
        chain = select(*columns).where(_RUN.c.id.in_(runs)).cte('chain', recursive=True)
        # NOTE: a person's answer started what comes after it, whatever asked the question
        chain = chain.union(
            select(*columns).where(
                _RUN.c.id == chain.c.parent_run_id,
                chain.c.interaction_id.is_(None),
            ),
        )
        rows = (await self.session.execute(select(chain))).all()
        return Sources(
            runs=frozenset(runs),
            schedules=frozenset(row.schedule_id for row in rows if row.schedule_id),
            callbacks=frozenset(row.callback_id for row in rows if row.callback_id),
        )

    async def pause(
        self,
        chat_id: UUID,
        sources: Sources,
        owner: Owner,
        now: datetime,
    ) -> tuple[list[tuple[UUID, str]], bool]:
        """Pause the schedules behind the runs; says too whether one of others goes on."""
        account = _SCHEDULE.c.origin_scope['account'].as_string()
        behind = and_(
            _SCHEDULE.c.id.in_(sources.schedules),
            _SCHEDULE.c.chat_id == chat_id,
            _SCHEDULE.c.status == 'active',
        )
        paused = await self.session.execute(
            update(_SCHEDULE)
            .where(
                behind,
                _SCHEDULE.c.task_id.is_(None),
                or_(
                    true() if owner.everyone else false(),
                    account.is_(None),
                    account == str(owner.account),
                ),
            )
            .values(status='paused', next_run_at=None, updated_at=now)
            .returning(_SCHEDULE.c.id, _SCHEDULE.c.prompt),
        )
        rows = [(cast(UUID, row.id), str(row.prompt)) for row in paused]
        left = await self.session.scalar(
            select(_SCHEDULE.c.id).where(behind).limit(1),
        )
        return rows, left is not None

    async def revoke(
        self,
        chats: Collection[UUID],
        sources: Sources,
        tasks: Collection[UUID],
        now: datetime,
    ) -> None:
        # NOTE: a run of the task that ended long ago may have handed one out too
        makers = (
            select(_RUN.c.id)
            .where(or_(_RUN.c.id.in_(sources.runs), _RUN.c.task_id.in_(tasks)))
            .cte('makers', recursive=True)
        )
        # A job's private turn holds its parent claim but belongs to another chat.
        makers = makers.union(
            select(_RUN.c.id).where(
                _RUN.c.parent_run_id == makers.c.id,
                _RUN.c.parent_claim.is_not(None),
            ),
        )
        await self.session.execute(
            update(_CALLBACK)
            .where(
                _CALLBACK.c.revoked_at.is_(None),
                or_(
                    _CALLBACK.c.parent_run_id.in_(select(makers.c.id)),
                    and_(
                        _CALLBACK.c.chat_id.in_(chats),
                        _CALLBACK.c.id.in_(sources.callbacks),
                    ),
                ),
            )
            .values(revoked_at=now),
        )

    async def _runs(
        self,
        chats: Collection[UUID],
        where: ColumnElement[bool],
    ) -> set[UUID]:
        rows = await self.session.scalars(
            select(_RUN.c.id).where(_RUN.c.chat_id.in_(chats), _LIVE, where),
        )
        return {run for run in rows if isinstance(run, UUID)}

    def _family(self, runs: Collection[UUID]) -> ColumnElement[bool]:
        """The turns that wait for these runs, and whatever all of them started."""
        columns = (
            _RUN.c.id,
            _RUN.c.parent_run_id,
            _RUN.c.runtime_kind,
            _RUN.c.kind,
        )
        waiting = (
            select(*columns).where(_RUN.c.id.in_(runs)).cte('waiting', recursive=True)
        )
        waiting = waiting.union(
            select(*columns).where(
                _RUN.c.id == waiting.c.parent_run_id,
                waiting.c.runtime_kind == 'runner',
                waiting.c.kind == TURN,
            ),
        )
        started = select(waiting.c.id).cte('started', recursive=True)
        started = started.union(
            select(_RUN.c.id)
            .select_from(
                _RUN.outerjoin(_CALLBACK, _CALLBACK.c.id == _RUN.c.callback_id),
            )
            .join(
                started,
                started.c.id.in_((_RUN.c.parent_run_id, _CALLBACK.c.parent_run_id)),
            ),
        )
        return _RUN.c.id.in_(select(started.c.id))
