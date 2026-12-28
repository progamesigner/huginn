from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.runs import ExecutorTarget, RunOrigin
from app.core.channels import conversation_channel
from app.core.config.registry import HuginnConfig
from app.core.cursors import Cursor
from app.core.exceptions import ForbiddenAgentError, InvalidRequestError
from app.core.executors import executor_selection
from app.core.schema import Collection
from app.core.targets import TargetRequest, TargetScope
from app.features.channels.config import CHANNELS
from app.features.conversations.providers import ConversationRecord, lock_chats
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import ScheduleServiceContract
from .entities import RunScope, ScheduleSpec, ScheduleStatus
from .exceptions import ForbiddenExecutorError, ForbiddenRunsError, RunNotFoundError
from .repositories.repository import upsert_conversation
from .repositories.schedules import ScheduleRepository
from .repositories.tasks import check_task
from .schedule_schemas import CreateSchedule, PatchSchedule, ScheduleView
from .schedules import next_run, resume_schedule
from .sources.sqlalchemy import TriggerScheduleRecord


class ScheduleHTTP:
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        schedules: ScheduleServiceContract,
        identities: IdentityResolutionServiceContract,
    ) -> None:
        self.database, self.guid, self.clock, self.config = (
            database,
            guid,
            clock,
            config,
        )
        self.schedules, self.identities = schedules, identities

    def scope(self, client: ApiClient) -> TargetScope:
        if client.run_executors is None:
            raise ForbiddenRunsError('API key has no access to schedules')
        return TargetScope(
            client,
            frozenset(self.config.section(CHANNELS).root)
            if CHANNELS.key in self.config.sections
            else frozenset(),
        )

    def check(
        self,
        client: ApiClient,
        agent: str,
        executor: ExecutorTarget | None,
        *,
        hidden: bool = False,
    ) -> None:
        if agent not in client.agents:
            if hidden:
                raise RunNotFoundError('Schedule not found')
            raise ForbiddenAgentError('API key may not target this agent')
        if executor is not None:
            if not isinstance(executor, str):
                name = executor_selection(executor).executor
            else:
                name = executor
            if client.run_executors != '*' and (
                client.run_executors is None or name not in client.run_executors
            ):
                if hidden:
                    raise RunNotFoundError('Schedule not found')
                raise ForbiddenExecutorError('API key may not use this executor')

    @staticmethod
    def view(
        row: TriggerScheduleRecord,
        channel: str,
        chat: str,
        client: ApiClient,
    ) -> ScheduleView:
        from app.contracts.runs import ExecutorSelection

        return ScheduleView(
            id=row.id,
            target=TargetRequest(
                channel='http'
                if client.messages is None and channel == conversation_channel(client)
                else channel,
                chat=chat,
            ),
            agent=row.agent,
            prompt=row.prompt,
            rrule=row.rrule,
            timezone=row.time_zone,
            status=cast(ScheduleStatus, row.status),
            next_run_at=row.next_run_at,
            executor=row.executor
            if row.model is None or row.executor is None
            else ExecutorSelection(executor=row.executor, model=row.model),
            kind=row.kind,
            timeout_s=row.timeout_s,
            max_attempts=row.max_attempts,
            created_at=row.created_at,
        )

    async def origin(
        self,
        client: ApiClient,
        channel: str,
        chat: str,
        agent: str,
    ) -> RunOrigin:
        principal = (
            await self.identities.resolve('http', client.key, client.asserted_user)
            if client.asserted_user is not None
            else None
        )
        return RunOrigin(
            agent=agent,
            channel=channel,
            chat=chat,
            actor=principal.stable_key
            if principal is not None
            else f'service:{client.key}',
            account=str(principal.user_id)
            if isinstance(principal, LinkedPrincipal)
            else None,
            handle=principal.handle if isinstance(principal, LinkedPrincipal) else None,
            display_name=principal.display_name
            if isinstance(principal, LinkedPrincipal)
            else None,
            memory_scope=principal.memory_scope
            if isinstance(principal, LinkedPrincipal)
            else None,
            bindings=principal.bindings
            if isinstance(principal, LinkedPrincipal)
            else (),
            denied_tools=tuple(sorted(client.denied_tools)),
        )

    def run_scope(
        self,
        client: ApiClient,
        channel: str,
        chat: str,
        agent: str,
    ) -> RunScope:
        return RunScope(
            creator=f'agent:{agent}',
            channel=channel,
            chat=chat,
            executors=None if client.run_executors == '*' else client.run_executors,
            executor_models=dict(reversed(client.run_executor_models)),
        )

    async def create(self, body: CreateSchedule, client: ApiClient) -> ScheduleView:
        target = self.scope(client).target(
            body.target.channel if body.target else None,
            body.target.chat if body.target else None,
        )
        if target.chat is None:
            raise InvalidRequestError('Schedule target chat is required')
        self.check(client, body.agent, body.executor)
        origin = await self.origin(client, target.channel, target.chat, body.agent)
        scope = self.run_scope(client, target.channel, target.chat, body.agent)
        spec, due = self.schedules.prepare(
            scope,
            ScheduleSpec(
                start=body.at,
                rrule=body.rrule or body.cron or 'FREQ=DAILY;COUNT=1',
                timezone=body.timezone,
                prompt=body.prompt,
                kind=body.kind,
                executor=body.executor,
                origin_scope=origin,
                timeout_s=body.timeout_s,
                max_attempts=body.max_attempts,
            ),
        )
        if due is None:
            raise InvalidRequestError('Schedule has no upcoming occurrence')
        async with self.database.transaction() as session:
            saved = await ScheduleRepository(session, self.guid).save(
                scope,
                spec,
                due,
                None,
                self.clock.now(),
            )
            row = await session.get(TriggerScheduleRecord, saved.id)
            if row is None:
                raise RuntimeError('Created schedule disappeared')
            return self.view(row, target.channel, target.chat, client)

    async def listing(
        self,
        client: ApiClient,
        channel: str | None,
        chat: str | None,
        agent: str | None,
        cursor: str | None,
        limit: int,
    ) -> Collection[ScheduleView]:
        target = self.scope(client).target(channel, chat)
        if target.public_channel != 'http' and target.chat is None:
            raise InvalidRequestError('External target requires chat')
        if agent is not None:
            self.check(client, agent, None)
        codec = Cursor(
            'schedules',
            dict[str, JsonValue](
                {
                    'key': client.key,
                    'user': client.asserted_user,
                    'channel': target.channel,
                    'chat': target.chat,
                    'agent': agent,
                    'executors': '*'
                    if client.run_executors == '*'
                    else list[JsonValue](sorted(client.run_executors or ())),
                },
            ),
        )
        query = (
            select(TriggerScheduleRecord, ConversationRecord.chat_id)
            .join(
                ConversationRecord,
                TriggerScheduleRecord.chat_id == ConversationRecord.id,
            )
            .where(
                ConversationRecord.channel == target.channel,
                TriggerScheduleRecord.agent.in_([agent] if agent else client.agents),
            )
        )
        if target.chat is not None:
            query = query.where(ConversationRecord.chat_id == target.chat)
        if client.run_executors != '*':
            query = query.where(
                TriggerScheduleRecord.executor.is_(None)
                | TriggerScheduleRecord.executor.in_(client.run_executors or ()),
            )
        if cursor is not None:
            created, schedule_id = codec.decode_time_uuid(cursor)
            query = query.where(
                tuple_(TriggerScheduleRecord.created_at, TriggerScheduleRecord.id)
                < tuple_(created, schedule_id),
            )
        async with self.database.session() as session:
            rows = list(
                (
                    await session.execute(
                        query.order_by(
                            TriggerScheduleRecord.created_at.desc(),
                            TriggerScheduleRecord.id.desc(),
                        ).limit(limit + 1),
                    )
                ).all(),
            )
            data = [
                self.view(row, target.channel, chat_id, client)
                for row, chat_id in rows[:limit]
            ]
        last = rows[limit - 1][0] if len(rows) > limit else None
        return Collection(
            data=data,
            next_cursor=codec.encode([last.created_at.isoformat(), str(last.id)])
            if last is not None
            else None,
        )

    async def record(
        self,
        session: AsyncSession,
        identifier: UUID,
        client: ApiClient,
    ) -> tuple[TriggerScheduleRecord, ConversationRecord]:
        scope = self.scope(client)
        chat_id = await session.scalar(
            select(TriggerScheduleRecord.chat_id).where(
                TriggerScheduleRecord.id == identifier,
            ),
        )
        if chat_id is None:
            raise RunNotFoundError('Schedule not found')
        try:
            await lock_chats(session, [chat_id])
        except LookupError:
            raise RunNotFoundError('Schedule not found') from None
        row = await session.scalar(
            select(TriggerScheduleRecord)
            .where(
                TriggerScheduleRecord.id == identifier,
                TriggerScheduleRecord.chat_id == chat_id,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True),
        )
        if row is None:
            raise RunNotFoundError('Schedule not found')
        chat = await session.get(ConversationRecord, row.chat_id)
        if chat is None:
            raise RunNotFoundError('Schedule not found')
        scope.resource(
            chat.channel,
            chat.chat_id,
            row.agent,
            not_found=RunNotFoundError,
        )
        self.check(client, row.agent, row.executor, hidden=True)
        return row, chat

    async def patch(
        self,
        identifier: UUID,
        body: PatchSchedule,
        client: ApiClient,
    ) -> ScheduleView:
        async with self.database.transaction() as session:
            row, chat = await self.record(session, identifier, client)
            values = {
                'agent': row.agent,
                'prompt': row.prompt,
                'timezone': row.time_zone,
                'rrule': row.rrule,
                'executor': row.executor
                if row.model is None or row.executor is None
                else {'executor': row.executor, 'model': row.model},
                'kind': row.kind,
                'timeout_s': row.timeout_s,
                'max_attempts': row.max_attempts,
                'target': {
                    'channel': 'http'
                    if client.messages is None
                    and chat.channel == conversation_channel(client)
                    else chat.channel,
                    'chat': chat.chat_id,
                },
            }
            supplied = body.model_dump(
                mode='json',
                exclude_unset=True,
                exclude={'status'},
            )
            if body.model_fields_set & {'at', 'cron'}:
                values.pop('rrule')
            values.update(supplied)
            merged = CreateSchedule.model_validate(values)
            target = self.scope(client).target(
                merged.target.channel if merged.target else None,
                merged.target.chat if merged.target else None,
            )
            if target.chat is None:
                raise InvalidRequestError('Schedule target chat is required')
            self.check(client, merged.agent, merged.executor)
            origin = await self.origin(
                client,
                target.channel,
                target.chat,
                merged.agent,
            )
            # NOTE: editing never lifts the denials the schedule was created under
            previous = (
                None
                if row.origin_scope is None
                else RunOrigin.model_validate(row.origin_scope, strict=False)
            )
            if previous is not None:
                moved = (target.channel, target.chat) != (chat.channel, chat.chat_id)
                origin = origin.model_copy(
                    update={
                        'thread_key': '' if moved else previous.thread_key,
                        'denied_tools': tuple(
                            sorted({*previous.denied_tools, *origin.denied_tools}),
                        ),
                        'participants': tuple(
                            sorted({*previous.participants, *origin.participants}),
                        ),
                    },
                )
            scope = self.run_scope(client, target.channel, target.chat, merged.agent)
            recurrence_changed = bool(body.model_fields_set & {'at', 'rrule', 'cron'})
            timing = None
            if not recurrence_changed:
                due = row.next_run_at
                if (
                    'timezone' in body.model_fields_set
                    and row.rrule != 'FREQ=DAILY;COUNT=1'
                    and due is not None
                ):
                    due = next_run(
                        row.rrule,
                        merged.timezone,
                        self.clock.now(),
                        dtstart=row.dtstart_at,
                    )
                timing = (row.dtstart_at, due)
            spec, due = self.schedules.prepare(
                scope,
                ScheduleSpec(
                    start=merged.at,
                    rrule=merged.rrule or merged.cron or 'FREQ=DAILY;COUNT=1',
                    timezone=merged.timezone,
                    prompt=merged.prompt,
                    executor=merged.executor,
                    kind=merged.kind,
                    origin_scope=origin,
                    timeout_s=merged.timeout_s,
                    max_attempts=merged.max_attempts,
                ),
                timing=timing,
            )
            row.chat_id = await upsert_conversation(
                session,
                self.guid,
                target.channel,
                target.chat,
                self.clock.now(),
            )
            if row.task_id is not None:
                await check_task(session, row.task_id, row.chat_id)
            row.agent, row.prompt, row.time_zone, row.rrule = (
                merged.agent,
                spec.prompt,
                spec.timezone,
                spec.rrule,
            )
            row.executor = (
                executor_selection(spec.executor).executor
                if spec.executor is not None
                else None
            )
            row.model = (
                executor_selection(spec.executor).model
                if spec.executor is not None
                else None
            )
            row.origin_scope = origin.model_dump(mode='json')
            row.kind, row.timeout_s, row.max_attempts = (
                spec.kind,
                spec.timeout_s,
                spec.max_attempts,
            )
            row.dtstart_at, row.next_run_at, row.updated_at = (
                spec.start or row.dtstart_at,
                due,
                self.clock.now(),
            )
            if recurrence_changed and row.status == 'completed':
                row.status, row.run_count = 'active', 0
            if body.status is not None and row.status not in {'active', 'paused'}:
                raise InvalidRequestError(
                    f'This schedule is {row.status}; give it a new recurrence first',
                )
            if body.status == 'active' and row.status == 'paused':
                resume_schedule(row, self.clock.now())
            elif 'paused' in (body.status, row.status):
                row.status, row.next_run_at = 'paused', None
            await session.flush()
            return self.view(row, target.channel, target.chat, client)

    async def delete(self, identifier: UUID, client: ApiClient) -> None:
        async with self.database.transaction() as session:
            await self.record(session, identifier, client)
            await session.execute(
                delete(TriggerScheduleRecord).where(
                    TriggerScheduleRecord.id == identifier,
                ),
            )
