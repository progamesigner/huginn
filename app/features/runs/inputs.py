from datetime import timedelta
from typing import override
from uuid import UUID

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundMessage, StoredAttachment, TurnInputsContract
from app.contracts.runs import RUN_CHANNEL, CardQueueContract, RunClaim, RunOrigin
from app.core.channels import topic_key
from app.features.conversations.providers import (
    EventBlobRecord,
    EventConversationRecord,
    EventRecord,
    bind_conversation,
    check_claim,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .entities import TURN
from .repositories.background import TurnRepository
from .repositories.repository import _workspace, upsert_conversation
from .sources.sqlalchemy import AgentRunRecord, TurnInputRecord

# Only the chat creator can prove there is no prior segment, pending interaction or tail.
_ADMIT = text("""
    WITH created AS (
        INSERT INTO chat (id, channel, external_id, created_at, updated_at)
        VALUES (:chat, :channel, :external, :now, :now)
        ON CONFLICT (channel, external_id) DO NOTHING
        RETURNING id
    ), segment AS (
        INSERT INTO conversation (id, chat_id, thread_key, started_at, last_seq)
        SELECT :segment, id, :thread, :now, 0 FROM created
        RETURNING id, chat_id
    ), queued AS (
        INSERT INTO agent_run (
            id, chat_id, conversation_id, topic_key, agent, runtime_kind, kind,
            workspace_key, prompt, payload, origin_scope, notify_policy, timeout_s,
            max_attempts, not_before_at, created_by, created_at, updated_at, output
        )
        SELECT :run, chat_id, id, :topic, :agent, 'api', :kind,
               :workspace, '', jsonb_build_object('batch', CAST(:batch AS boolean)),
               CAST(:origin AS jsonb), 'none', 300, 3, :now, :creator, :now, :now, 'null'::jsonb
        FROM segment
        WHERE NOT EXISTS (
            SELECT FROM turn_input WHERE channel = :channel AND update_id = :update
        )
        RETURNING id
    ), accepted AS (
        INSERT INTO turn_input (id, channel, update_id, run_id, message)
        SELECT :input, :channel, :update, id, CAST(:message AS jsonb) FROM queued
        RETURNING id
    )
    SELECT EXISTS (SELECT FROM created),
           (SELECT id FROM chat WHERE channel = :channel AND external_id = :external),
           (SELECT pg_notify(:wake, 'queued') FROM accepted)
""")


def _origin(
    message: InboundMessage,
    agent: str,
    conversation: UUID | None,
) -> RunOrigin:
    return RunOrigin(
        agent=agent,
        actor='',
        channel=message.channel,
        chat=message.chat,
        thread_key=message.thread_key,
        conversation_id=conversation,
        message_id=message.id,
    )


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
            if message.interaction_id is not None or message.bot_channel is not None:
                await self._insert(session, message, agent)
                return
            chat = self.guid.generate()
            segment = EventConversationRecord(
                id=self.guid.generate(),
                chat_id=chat,
                thread_key=message.thread_key,
            )
            created, existing, _ = (
                await session.execute(
                    _ADMIT,
                    {
                        'chat': chat,
                        'channel': message.channel,
                        'external': message.chat,
                        'now': self.clock.now(),
                        'segment': segment.id,
                        'thread': message.thread_key,
                        'run': self.guid.generate(),
                        'topic': topic_key(chat, message.thread_key),
                        'agent': agent,
                        'kind': TURN,
                        'workspace': _workspace(segment),
                        'batch': message.command is None,
                        'origin': _origin(message, agent, None).model_dump_json(),
                        'creator': f'telegram:{message.channel}',
                        'input': self.guid.generate(),
                        'update': int(message.event),
                        'message': message.model_dump_json(),
                        'wake': RUN_CHANNEL,
                    },
                )
            ).one()
            if not created:
                # A concurrent winner can be invisible until the next statement.
                await self._insert(session, message, agent, chat=existing)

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
                    TurnInputRecord.channel == (message.bot_channel or message.channel),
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
        *,
        chat: UUID | None = None,
    ) -> None:
        chat = chat or await upsert_conversation(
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
                    TurnInputRecord.channel == (message.bot_channel or message.channel),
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
            message.bot_channel is not None
            or message.command is not None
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
            origin = _origin(message, agent, conversation)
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
        await session.execute(
            insert(TurnInputRecord)
            .values(
                id=identifier,
                channel=message.bot_channel or message.channel,
                update_id=update,
                run_id=run,
                message=message.model_dump(mode='json'),
            )
            .returning(func.pg_notify(RUN_CHANNEL, 'queued')),
        )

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
