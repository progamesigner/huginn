from datetime import timedelta
from typing import override
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundMessage, StoredAttachment, TurnInputsContract
from app.contracts.runs import CardQueueContract, RunClaim, RunOrigin
from app.core.channels import topic_key
from app.features.conversations.providers import (
    EventBlobRecord,
    EventRecord,
    bind_conversation,
    check_claim,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .entities import TURN
from .repositories.background import TurnRepository
from .repositories.repository import RunRepository, _workspace, upsert_conversation
from .sources.sqlalchemy import AgentRunRecord, TurnInputRecord


class TurnInputs(TurnInputsContract, CardQueueContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock

    @override
    async def enqueue_card(
        self,
        session: AsyncSession,
        chat: UUID,
        origin: RunOrigin,
        prompt: str,
        task: UUID | None,
    ) -> None:
        await TurnRepository(session, self.guid).continuation(
            chat,
            origin,
            prompt,
            task,
            self.clock.now(),
        )

    @override
    async def enqueue(self, message: InboundMessage, agent: str) -> None:
        async with self.database.transaction() as session:
            await self._insert(session, message, agent)

    @override
    async def answer(
        self,
        session: AsyncSession,
        message: InboundMessage,
        agent: str,
        conversation: UUID | None,
        task: UUID | None,
        account: UUID | None,
        claim: RunClaim | None,
    ) -> None:
        if claim is None:
            await self._insert(session, message, agent, conversation, task, account)
            return
        await check_claim(session, claim, 'write')
        row = (
            await session.scalars(
                select(TurnInputRecord).where(
                    TurnInputRecord.run_id == claim.run,
                    TurnInputRecord.channel == message.channel,
                    TurnInputRecord.update_id == int(message.event),
                ),
            )
        ).one()
        if not isinstance(row.message, dict):
            raise TypeError('Missing claimed input')
        row.message = {**row.message, 'interaction_id': str(message.interaction_id)}
        run = await session.get(AgentRunRecord, claim.run)
        if run is None:
            raise LookupError('Missing claimed turn')
        run.interaction_id = message.interaction_id
        run.task_id = task
        run.account_id = account

    async def _insert(
        self,
        session: AsyncSession,
        message: InboundMessage,
        agent: str,
        conversation: UUID | None = None,
        task: UUID | None = None,
        account: UUID | None = None,
    ) -> None:
        chat = await upsert_conversation(
            session,
            self.guid,
            message.channel,
            message.chat,
            self.clock.now(),
        )
        segment = await bind_conversation(
            session,
            self.guid,
            chat,
            self.clock.now(),
            thread_key=message.thread_key,
            conversation_id=conversation,
        )
        update = int(message.event)
        if (
            await session.scalar(
                select(TurnInputRecord.id).where(
                    TurnInputRecord.channel == message.channel,
                    TurnInputRecord.update_id == update,
                ),
            )
            is not None
        ):
            if message.interaction_id is not None:
                raise ValueError('Update already belongs to another input')
            return
        key = topic_key(chat, message.thread_key)
        creator = f'telegram:{message.channel}'
        separate = (
            message.command is not None
            or message.interaction_id is not None
            or bool(
                await session.scalar(
                    text(
                        'SELECT 1 FROM interaction i JOIN conversation c ON i.conversation_id=c.id '
                        "WHERE i.chat_id=:chat AND c.thread_key=:thread AND i.status='pending' "
                        "AND i.kind!='review' LIMIT 1",
                    ),
                    {'chat': chat, 'thread': message.thread_key},
                ),
            )
        )
        tail = await session.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.topic_key == key,
                AgentRunRecord.finished_at.is_(None),
            )
            .order_by(
                AgentRunRecord.created_at.desc(),
                AgentRunRecord.id.desc(),
            )
            .limit(1)
            .with_for_update(key_share=True),
        )
        if (
            not separate
            and tail is not None
            and tail.status == 'queued'
            and tail.created_by == creator
            and tail.payload == {'batch': True}
        ):
            run = tail.id
            previous = await session.scalar(
                select(TurnInputRecord.id)
                .where(
                    TurnInputRecord.run_id == run,
                )
                .order_by(TurnInputRecord.id.desc())
                .limit(1),
            )

        else:
            previous = None
            now = self.clock.now()
            run = self.guid.generate()
            origin = RunOrigin(
                agent=agent,
                actor='',
                channel=message.channel,
                chat=message.chat,
                thread_key=message.thread_key,
                conversation_id=conversation,
                message_id=message.id,
            )
            session.add(
                AgentRunRecord(
                    id=run,
                    chat_id=chat,
                    conversation_id=segment.id,
                    topic_key=key,
                    interaction_id=message.interaction_id,
                    task_id=task,
                    account_id=account,
                    agent=agent,
                    runtime_kind='api',
                    kind=TURN,
                    workspace_key=_workspace(segment),
                    prompt='',
                    payload={'batch': not separate},
                    origin_scope=origin.model_dump(mode='json'),
                    notify_policy='none',
                    timeout_s=300,
                    max_attempts=3,
                    not_before_at=now,
                    created_by=creator,
                    created_at=max(now, tail.created_at + timedelta.resolution)
                    if tail
                    else now,
                    updated_at=now,
                ),
            )
            await session.flush()
        identifier = self.guid.generate()
        if previous is not None and previous.int >= identifier.int:
            identifier = UUID(int=previous.int + 1)
        session.add(
            TurnInputRecord(
                id=identifier,
                channel=message.channel,
                update_id=update,
                run_id=run,
                message=message.model_dump(mode='json'),
            ),
        )
        await session.flush()
        await RunRepository(session, self.guid).wake('queued')

    @override
    async def load(self, run: UUID) -> tuple[tuple[InboundMessage, UUID | None], ...]:
        async with self.database.session() as session:
            rows = await session.scalars(
                select(TurnInputRecord)
                .where(
                    TurnInputRecord.run_id == run,
                )
                .order_by(TurnInputRecord.id),
            )
            items = [
                (InboundMessage.model_validate(row.message, strict=False), row.event_id)
                for row in rows
            ]
            if not any(event for _, event in items):
                return tuple(items)
            history = await session.execute(
                select(EventRecord, EventBlobRecord.blob_id)
                .outerjoin(
                    EventBlobRecord,
                    (EventRecord.id == EventBlobRecord.event_id)
                    & (EventBlobRecord.position == 0),
                )
                .where(
                    EventRecord.agent_run_id == run,
                    EventRecord.author == 'user',
                )
                .order_by(EventRecord.seq),
            )
            messages = {event: message for message, event in items if event}
            media = dict[UUID, list[StoredAttachment]]()
            root = None
            for part, blob in history:
                if part.id in messages:
                    root = part.id
                    if part.interaction_id is not None:
                        messages[root] = messages[root].model_copy(
                            update={'interaction_id': part.interaction_id},
                        )
                if (
                    root is None
                    or not isinstance(part.body, dict)
                    or 'media_kind' not in part.body
                ):
                    continue
                for original in messages[root].attachments:
                    if original.reference == part.body.get(
                        'reference',
                    ) and original.unique == part.body.get('unique'):
                        media.setdefault(root, []).append(
                            StoredAttachment(
                                **original.model_dump(),
                                blob=blob,
                                transcript=str(part.body.get('text') or ''),
                            ),
                        )
                        break
            return tuple(
                (
                    messages[event].model_copy(
                        update={'attachments': tuple(media.get(event, ()))},
                    )
                    if event
                    else message,
                    event,
                )
                for message, event in items
            )
