import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid7

from pydantic import JsonValue
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Integer,
    Text,
    and_,
    column,
    func,
    or_,
    select,
    table,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import DELIVERY_LEASE, RUN_CHANNEL, RunClaim
from app.core.exceptions import RunCancelledError
from app.features.conversations.providers import (
    AnchorRepository,
    EventConversationRecord,
    EventDraft,
    EventRepository,
    bind_conversation,
    lock_chats,
)
from app.features.triggers.config import TriggerConfig
from app.features.triggers.sources.sqlalchemy import (
    TriggerCallbackRecord,
    TriggerWebhookRecord,
)
from lib.database import GUID, Json, Timestamp
from lib.guid import GUIDManager
from lib.temporal import ClockContract

_CHAT = table(
    'chat',
    column('id', GUID()),
    column('channel', Text()),
    column('external_id', Text()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)

_TASK = table(
    'task',
    column('id', GUID()),
    column('status', Text()),
    schema='public',
)

_AGENT_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('conversation_id', GUID()),
    column('account_id', GUID()),
    column('agent', Text()),
    column('runtime_kind', Text()),
    column('kind', Text()),
    column('session_mode', Text()),
    column('status', Text()),
    column('workspace_key', Text()),
    column('prompt', Text()),
    column('payload', Json()),
    column('timeout_s', Integer()),
    column('attempt_count', Integer()),
    column('claim', BigInteger()),
    column('max_attempts', Integer()),
    column('not_before_at', Timestamp()),
    column('idempotency_key', Text()),
    column('created_by', Text()),
    column('webhook_id', GUID()),
    column('callback_id', GUID()),
    column('parent_run_id', GUID()),
    column('task_id', GUID()),
    column('output', Json()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    column('finished_at', Timestamp()),
    schema='public',
)

_DEFAULT_TRIGGER_TIMEOUT_S = 300


@dataclass(frozen=True)
class ClaimedDelivery:
    claim: RunClaim
    trigger_name: str
    delivery: UUID
    agent: str
    channel: str
    chat: str
    session_mode: str
    prompt: str
    answer: str | None
    failures: int
    account: UUID | None = None
    event_id: UUID | None = None
    denied_tools: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()
    thread_key: str = ''

    @property
    def id(self) -> UUID:
        return self.claim.run


def _names(value: object) -> tuple[str, ...]:
    return tuple(map(str, value)) if isinstance(value, list) else ()


def _held(claim: RunClaim) -> tuple[ColumnElement[bool], ...]:
    return _AGENT_RUN.c.id == claim.run, _AGENT_RUN.c.claim == claim.number


class DeliveryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _upsert_conversation(
        self,
        channel: str,
        chat: str,
        now: datetime,
    ) -> UUID:
        await self.session.execute(
            insert(_CHAT)
            .values(
                id=uuid7(),
                channel=channel,
                external_id=chat,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=['channel', 'external_id']),
        )
        chat_id = await self.session.scalar(
            select(_CHAT.c.id).where(
                _CHAT.c.channel == channel,
                _CHAT.c.external_id == chat,
            ),
        )
        if chat_id is None:
            raise LookupError(f'conversation {channel}:{chat} vanished')
        return cast(UUID, chat_id)

    async def _enqueue_run(
        self,
        *,
        id: UUID,
        chat_id: UUID,
        account_id: UUID | None,
        trigger_name: str,
        delivery: UUID,
        digest: str,
        agent: str,
        session_mode: str,
        prompt: str,
        now: datetime,
        webhook_id: UUID | None = None,
        callback_id: UUID | None = None,
        maker_run_id: UUID | None = None,
        denied_tools: tuple[str, ...] = (),
        participants: tuple[str, ...] = (),
        thread_key: str = '',
    ) -> None:
        existing = await self.session.scalar(
            select(_AGENT_RUN.c.id).where(
                _AGENT_RUN.c.created_by == f'trigger:{trigger_name}',
                _AGENT_RUN.c.idempotency_key == str(delivery),
            ),
        )
        if existing is not None:
            return
        conversation = await bind_conversation(
            self.session,
            GUIDManager(),
            chat_id,
            now,
            thread_key=thread_key,
        )
        normalized_mode = 'shared' if session_mode == 'shared' else 'isolated'
        # NOTE: the same key a runner's run in this topic takes, see RunRepository
        owner = conversation.id if conversation.thread_key else chat_id
        workspace_key = (
            f'run:{id}' if normalized_mode == 'isolated' else f'conv:{owner}'
        )
        maker = _AGENT_RUN.alias()
        await self.session.execute(
            insert(_AGENT_RUN)
            .values(
                id=id,
                chat_id=chat_id,
                conversation_id=conversation.id,
                # NOTE: a callback made for a task reports back to that task
                task_id=select(maker.c.task_id)
                .where(maker.c.id == maker_run_id)
                .scalar_subquery(),
                account_id=account_id,
                agent=agent,
                runtime_kind='api',
                kind='turn',
                session_mode=normalized_mode,
                status='queued',
                workspace_key=workspace_key,
                prompt=prompt,
                payload={
                    'trigger_name': trigger_name,
                    'delivery': str(delivery),
                    'digest': digest,
                }
                | ({'denied_tools': list(denied_tools)} if denied_tools else {})
                | ({'participants': list(participants)} if participants else {}),
                timeout_s=_DEFAULT_TRIGGER_TIMEOUT_S,
                attempt_count=0,
                max_attempts=3,
                not_before_at=now,
                idempotency_key=str(delivery),
                created_by=f'trigger:{trigger_name}',
                webhook_id=webhook_id,
                callback_id=callback_id,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=['created_by', 'idempotency_key'],
            ),
        )
        await self._wake('queued')

    async def accept(
        self,
        id: UUID,
        trigger_name: str,
        delivery: UUID,
        digest: str,
        target: TriggerConfig,
        prompt: str,
        now: datetime,
    ) -> None:
        chat_id = await self._upsert_conversation(
            target.channel,
            target.chat,
            now,
        )
        await self._enqueue_run(
            id=id,
            chat_id=chat_id,
            account_id=None,
            trigger_name=trigger_name,
            delivery=delivery,
            digest=digest,
            agent=target.agent,
            session_mode=target.session,
            prompt=prompt,
            now=now,
        )

    async def accept_webhook(
        self,
        id: UUID,
        webhook_id: UUID,
        token: str,
        delivery: UUID,
        digest: str,
        prompt: str,
        now: datetime,
    ) -> str:
        record = await self.session.scalar(
            select(TriggerWebhookRecord).where(TriggerWebhookRecord.id == webhook_id),
        )
        if record is None or record.status != 'active':
            return 'not_found'
        expected = record.secret_token_hash
        presented = hashlib.sha256(token.encode()).digest()
        if not token or not hmac.compare_digest(presented, expected):
            return 'unauthorized'
        await self._enqueue_run(
            id=id,
            chat_id=record.chat_id,
            account_id=record.account_id,
            trigger_name=f'webhook:{record.name}',
            delivery=delivery,
            digest=digest,
            agent=record.agent,
            session_mode=record.session_mode,
            prompt=prompt,
            now=now,
            webhook_id=record.id,
        )
        return 'accepted'

    async def issue_callback(
        self,
        id: UUID,
        token: str,
        agent: str,
        channel: str,
        chat: str,
        account: UUID | None,
        run: UUID | None,
        context: dict[str, JsonValue],
        max_uses: int,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        chat_id = await self._upsert_conversation(channel, chat, now)
        # A stop must see this callback when it revokes the run's URLs.
        await lock_chats(self.session, [chat_id])
        # An approval can outlive both its successful turn and the task it worked on.
        if run is not None and await self.session.scalar(
            select(_TASK.c.id).where(
                _AGENT_RUN.c.id == run,
                _TASK.c.id == _AGENT_RUN.c.task_id,
                _TASK.c.status == 'cancelled',
            ),
        ):
            raise RunCancelledError('The task was stopped')
        self.session.add(
            TriggerCallbackRecord(
                id=id,
                chat_id=chat_id,
                account_id=account,
                parent_run_id=run,
                agent=agent,
                token_hash=hashlib.sha256(token.encode()).digest(),
                context=context,
                max_uses=max_uses,
                expires_at=expires_at,
            ),
        )
        await self.session.flush()

    async def accept_callback(
        self,
        id: UUID,
        token: str,
        delivery: UUID,
        digest: str,
        prompt: str,
        now: datetime,
    ) -> str:
        token_hash = hashlib.sha256(token.encode()).digest()
        callback_chat = await self.session.scalar(
            select(TriggerCallbackRecord.chat_id).where(
                TriggerCallbackRecord.token_hash == token_hash,
            ),
        )
        if callback_chat is None:
            return 'not_found'
        await self.session.execute(
            select(_CHAT.c.id)
            .where(_CHAT.c.id == callback_chat)
            .with_for_update(key_share=True),
        )
        record = await self.session.scalar(
            select(TriggerCallbackRecord)
            .where(TriggerCallbackRecord.token_hash == token_hash)
            .with_for_update(key_share=True),
        )
        if (
            record is None
            or record.revoked_at is not None
            or record.expires_at <= now
            or record.use_count >= record.max_uses
        ):
            return 'not_found'
        record.use_count += 1
        full_prompt = prompt
        context = dict(record.context) if isinstance(record.context, dict) else {}
        denied = context.pop('denied_tools', None)
        participants = context.pop('participants', None)
        thread_key = context.pop('thread_key', None)
        if context:
            full_prompt = (
                f'{prompt}\n\nCallback context:\n'
                f'{json.dumps(context, ensure_ascii=False)}'
            )
        await self._enqueue_run(
            id=id,
            chat_id=record.chat_id,
            account_id=record.account_id,
            trigger_name=f'callback:{record.id}',
            delivery=delivery,
            digest=digest,
            agent=record.agent,
            session_mode='shared',
            prompt=full_prompt,
            now=now,
            callback_id=record.id,
            maker_run_id=record.parent_run_id,
            denied_tools=_names(denied),
            participants=_names(participants),
            thread_key=thread_key if isinstance(thread_key, str) else '',
        )
        return 'accepted'

    async def claim_due(
        self,
        now: datetime,
        lease: timedelta,
    ) -> ClaimedDelivery | None:
        """A queued run, or a running one whose lease lapsed, now running for `lease`."""
        row = (
            await self.session.execute(
                select(
                    _AGENT_RUN.c.id,
                    _AGENT_RUN.c.account_id,
                    _AGENT_RUN.c.agent,
                    _AGENT_RUN.c.session_mode,
                    _AGENT_RUN.c.prompt,
                    _AGENT_RUN.c.payload,
                    _AGENT_RUN.c.output,
                    _AGENT_RUN.c.attempt_count,
                    _AGENT_RUN.c.max_attempts,
                    _AGENT_RUN.c.status,
                    _AGENT_RUN.c.claim,
                    _CHAT.c.channel,
                    _CHAT.c.external_id,
                    func.coalesce(
                        select(EventConversationRecord.thread_key)
                        .where(
                            EventConversationRecord.id == _AGENT_RUN.c.conversation_id,
                        )
                        .scalar_subquery(),
                        '',
                    ).label('thread_key'),
                )
                .join(
                    _CHAT,
                    _AGENT_RUN.c.chat_id == _CHAT.c.id,
                )
                .where(
                    _AGENT_RUN.c.runtime_kind == 'api',
                    _AGENT_RUN.c.status.in_(('queued', 'running')),
                    _AGENT_RUN.c.created_by.startswith('trigger:'),
                    or_(
                        _AGENT_RUN.c.not_before_at <= now,
                        and_(
                            _AGENT_RUN.c.status == 'running',
                            # NOTE: no healthy lease is that far ahead; a wrong clock wrote it
                            _AGENT_RUN.c.not_before_at > now + 2 * DELIVERY_LEASE,
                        ),
                    ),
                )
                .order_by(_AGENT_RUN.c.not_before_at, _AGENT_RUN.c.id)
                .limit(1)
                .with_for_update(key_share=True, of=_AGENT_RUN, skip_locked=True),
            )
        ).one_or_none()
        if row is None:
            return None
        failures = row.attempt_count
        # NOTE: a lapsed lease means the worker died mid-turn, so it counts as a failed try
        if row.status == 'running':
            failures += 1
            if failures >= row.max_attempts:
                claim = RunClaim(run=row.id, number=row.claim)
                await self._end(claim, 'failed', failures, now)
                return await self.claim_due(now, lease)
        # NOTE: lease the run before committing so no DB transaction stays open during LLM work
        number = await self.session.scalar(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == row.id)
            .values(
                status='running',
                not_before_at=now + lease,
                attempt_count=failures,
                updated_at=now,
            )
            .returning(_AGENT_RUN.c.claim),
        )
        if number is None:
            raise RuntimeError('A locked run vanished')
        payload = row.payload if isinstance(row.payload, dict) else {}
        output = row.output if isinstance(row.output, dict) else {}
        answer = output.get('answer')
        return ClaimedDelivery(
            claim=RunClaim(run=row.id, number=number),
            trigger_name=str(payload.get('trigger_name', '')),
            delivery=UUID(str(payload.get('delivery', row.id))),
            agent=row.agent,
            channel=row.channel,
            chat=row.external_id,
            session_mode=row.session_mode,
            prompt=row.prompt,
            answer=answer if isinstance(answer, str) else None,
            failures=failures,
            account=row.account_id,
            denied_tools=_names(payload.get('denied_tools')),
            participants=_names(payload.get('participants')),
            thread_key=row.thread_key,
            event_id=UUID(output['event_id'])
            if isinstance(output.get('event_id'), str)
            else None,
        )

    async def renew_lease(
        self,
        claim: RunClaim,
        lease: timedelta,
        clock: ClockContract,
    ) -> None:
        held = await self.session.scalar(
            select(_AGENT_RUN.c.id)
            .where(*_held(claim), _AGENT_RUN.c.status == 'running')
            .with_for_update(key_share=True),
        )
        if held is None:
            return
        # NOTE: read once the row is held, so that waiting for it takes nothing off the lease
        now = clock.now()
        await self.session.execute(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == claim.run)
            .values(not_before_at=now + lease, updated_at=now),
        )

    async def recover_answer(self, id: UUID, now: datetime) -> str | None:
        children = list(
            await self.session.scalars(
                select(_AGENT_RUN.c.id).where(_AGENT_RUN.c.parent_run_id == id),
            ),
        )
        saved = await EventRepository(
            self.session,
            GUIDManager(),
            now,
        ).completed_output([id, *children])
        if saved is None:
            return None
        answer = saved.body.get('text') if isinstance(saved.body, dict) else None
        return (
            answer.strip() or 'Trigger event processed.'
            if isinstance(answer, str)
            else None
        )

    async def record_answer(
        self,
        claim: RunClaim,
        answer: str,
        due: datetime,
        now: datetime,
    ) -> None:
        id = claim.run
        parent = (
            await self.session.execute(
                select(
                    _AGENT_RUN.c.chat_id,
                    _AGENT_RUN.c.conversation_id,
                    _AGENT_RUN.c.agent,
                    _AGENT_RUN.c.kind,
                    _AGENT_RUN.c.session_mode,
                    _AGENT_RUN.c.output,
                ).where(_AGENT_RUN.c.id == id),
            )
        ).one_or_none()
        if (
            parent is not None
            and parent.chat_id is not None
            and parent.conversation_id is not None
        ):
            await bind_conversation(
                self.session,
                GUIDManager(),
                parent.chat_id,
                now,
                conversation_id=parent.conversation_id,
            )
        checkpoint = {'answer': answer}
        if (
            parent is not None
            and isinstance(parent.output, dict)
            and isinstance(parent.output.get('event_id'), str)
        ):
            checkpoint['event_id'] = parent.output['event_id']
        kept = await self.session.scalar(
            update(_AGENT_RUN)
            .where(
                *_held(claim),
                _AGENT_RUN.c.status == 'running',
            )
            .values(
                output=checkpoint,
                not_before_at=due,
                attempt_count=0,
                updated_at=now,
            )
            .returning(_AGENT_RUN.c.id),
        )
        if (
            kept is not None
            and parent is not None
            and parent.conversation_id is not None
            and not (
                isinstance(parent.output, dict)
                and isinstance(parent.output.get('answer'), str)
            )
        ):
            events = await EventRepository(self.session, GUIDManager(), now).append(
                parent.conversation_id,
                [
                    EventDraft(
                        kind='run_result',
                        author='agent',
                        agent=parent.agent,
                        agent_run_id=id,
                        body={
                            'text': answer,
                            'run_kind': parent.kind,
                            'delivery': {
                                'enabled': parent.session_mode != 'shared',
                                'agent': parent.agent,
                                'kind': 'turn_reply',
                            },
                            'status': 'succeeded',
                        },
                    ),
                ],
            )
            saved = (
                await EventRepository(
                    self.session,
                    GUIDManager(),
                    now,
                ).completed_output([id])
                if parent.session_mode == 'shared'
                else None
            )
            event_id = saved.id if saved is not None else events[0].id
            await self.session.execute(
                update(_AGENT_RUN)
                .where(_AGENT_RUN.c.id == id)
                .values(
                    output={'answer': answer, 'event_id': str(event_id)},
                ),
            )
        # NOTE: cancelled while the turn answered, so it ends now instead of at its lease
        if kept is None:
            await self._finish_cancelled(claim, now)
            await self._wake('finished')

    async def mark_notified(
        self,
        claim: RunClaim,
        now: datetime,
        external_id: str | None = None,
    ) -> None:
        if external_id is not None:
            row = (
                await self.session.execute(
                    select(
                        _CHAT.c.channel,
                        _CHAT.c.external_id,
                        _AGENT_RUN.c.agent,
                        _AGENT_RUN.c.output,
                    )
                    .join(_AGENT_RUN, _AGENT_RUN.c.chat_id == _CHAT.c.id)
                    .where(_AGENT_RUN.c.id == claim.run),
                )
            ).one_or_none()
            if (
                row is not None
                and isinstance(row.output, dict)
                and isinstance(row.output.get('event_id'), str)
            ):
                await AnchorRepository(self.session, GUIDManager()).record(
                    row.channel,
                    row.external_id,
                    external_id,
                    'turn_reply',
                    now,
                    event_id=UUID(row.output['event_id']),
                    agent=row.agent,
                )
        await self._end(claim, 'succeeded', 0, now)

    async def record_failure(
        self,
        claim: RunClaim,
        failures: int,
        now: datetime,
        *,
        max_attempts: int = 3,
    ) -> None:
        """Count the failed try, unless another worker has taken the run over since."""
        held = await self.session.scalar(
            select(_AGENT_RUN.c.id)
            .where(*_held(claim))
            .with_for_update(key_share=True),
        )
        if held is None:
            return
        if failures >= max_attempts:
            await self._end(claim, 'failed', failures, now)
            return
        # NOTE: a cancel while the turn failed wins; the run is not queued again
        requeued = await self.session.scalar(
            update(_AGENT_RUN)
            .where(*_held(claim), _AGENT_RUN.c.status == 'running')
            .values(
                status='queued',
                attempt_count=failures,
                not_before_at=now + timedelta(seconds=30 * failures),
                updated_at=now,
            )
            .returning(_AGENT_RUN.c.id),
        )
        if requeued is not None:
            await self._wake('queued')
        else:
            await self._end(claim, 'cancelled', failures, now)

    async def _end(
        self,
        claim: RunClaim,
        status: str,
        failures: int,
        now: datetime,
    ) -> None:
        """End a running run as `status`; one cancelled meanwhile stays cancelled."""
        await self.session.execute(
            update(_AGENT_RUN)
            .where(*_held(claim), _AGENT_RUN.c.status == 'running')
            .values(
                status=status,
                attempt_count=failures,
                finished_at=now,
                updated_at=now,
            ),
        )
        await self._finish_cancelled(claim, now)
        await self._wake('finished')

    async def _finish_cancelled(self, claim: RunClaim, now: datetime) -> None:
        await self.session.execute(
            update(_AGENT_RUN)
            .where(
                *_held(claim),
                _AGENT_RUN.c.status == 'cancelled',
                _AGENT_RUN.c.finished_at.is_(None),
            )
            .values(finished_at=now, updated_at=now),
        )

    async def _wake(self, signal: str) -> None:
        # NOTE: delivered on commit, so a woken waiter sees the run
        await self.session.execute(select(func.pg_notify(RUN_CHANNEL, signal)))
