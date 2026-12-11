import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid7

from pydantic import JsonValue
from sqlalchemy import Integer, Text, column, func, select, table, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RUN_CHANNEL
from app.features.triggers.config import TriggerConfig
from app.features.triggers.sources.sqlalchemy import (
    TriggerCallbackRecord,
    TriggerWebhookRecord,
)
from lib.database import GUID, Json, Timestamp

_CONVERSATION = table(
    'conversation',
    column('id', GUID()),
    column('channel', Text()),
    column('chat_id', Text()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)

_AGENT_RUN = table(
    'agent_run',
    column('id', GUID()),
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
    column('max_attempts', Integer()),
    column('not_before_at', Timestamp()),
    column('idempotency_key', Text()),
    column('created_by', Text()),
    column('webhook_id', GUID()),
    column('callback_id', GUID()),
    column('output', Json()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    column('finished_at', Timestamp()),
    schema='public',
)

_DEFAULT_TRIGGER_TIMEOUT_S = 300


@dataclass(frozen=True)
class ClaimedDelivery:
    id: UUID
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
            insert(_CONVERSATION)
            .values(
                id=uuid7(),
                channel=channel,
                chat_id=chat,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=['channel', 'chat_id']),
        )
        conversation_id = await self.session.scalar(
            select(_CONVERSATION.c.id).where(
                _CONVERSATION.c.channel == channel,
                _CONVERSATION.c.chat_id == chat,
            ),
        )
        if conversation_id is None:
            raise LookupError(f'conversation {channel}:{chat} vanished')
        return cast(UUID, conversation_id)

    async def _enqueue_run(
        self,
        *,
        id: UUID,
        conversation_id: UUID,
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
    ) -> None:
        normalized_mode = 'shared' if session_mode == 'shared' else 'isolated'
        workspace_key = (
            f'run:{id}' if normalized_mode == 'isolated' else f'conv:{conversation_id}'
        )
        await self.session.execute(
            insert(_AGENT_RUN)
            .values(
                id=id,
                conversation_id=conversation_id,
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
                },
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
        conversation_id = await self._upsert_conversation(
            target.channel,
            target.chat,
            now,
        )
        await self._enqueue_run(
            id=id,
            conversation_id=conversation_id,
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
            conversation_id=record.conversation_id,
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
        context: dict[str, JsonValue],
        max_uses: int,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        self.session.add(
            TriggerCallbackRecord(
                id=id,
                conversation_id=await self._upsert_conversation(channel, chat, now),
                account_id=account,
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
        record = await self.session.scalar(
            select(TriggerCallbackRecord)
            .where(TriggerCallbackRecord.token_hash == token_hash)
            .with_for_update(),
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
        if isinstance(record.context, dict) and record.context:
            full_prompt = (
                f'{prompt}\n\nCallback context:\n'
                f'{json.dumps(record.context, ensure_ascii=False)}'
            )
        await self._enqueue_run(
            id=id,
            conversation_id=record.conversation_id,
            account_id=record.account_id,
            trigger_name=f'callback:{record.id}',
            delivery=delivery,
            digest=digest,
            agent=record.agent,
            session_mode='shared',
            prompt=full_prompt,
            now=now,
            callback_id=record.id,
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
                    _CONVERSATION.c.channel,
                    _CONVERSATION.c.chat_id,
                )
                .join(
                    _CONVERSATION,
                    _AGENT_RUN.c.conversation_id == _CONVERSATION.c.id,
                )
                .where(
                    _AGENT_RUN.c.runtime_kind == 'api',
                    _AGENT_RUN.c.status.in_(('queued', 'running')),
                    _AGENT_RUN.c.created_by.startswith('trigger:'),
                    _AGENT_RUN.c.not_before_at <= now,
                )
                .order_by(_AGENT_RUN.c.not_before_at, _AGENT_RUN.c.id)
                .limit(1)
                .with_for_update(of=_AGENT_RUN, skip_locked=True),
            )
        ).one_or_none()
        if row is None:
            return None
        failures = row.attempt_count
        # NOTE: a lapsed lease means the worker died mid-turn, so it counts as a failed try
        if row.status == 'running':
            failures += 1
            if failures >= row.max_attempts:
                await self._end(row.id, 'failed', failures, now)
                return await self.claim_due(now, lease)
        # NOTE: lease the run before committing so no DB transaction stays open during LLM work
        await self.session.execute(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == row.id)
            .values(
                status='running',
                not_before_at=now + lease,
                attempt_count=failures,
                updated_at=now,
            ),
        )
        payload = row.payload if isinstance(row.payload, dict) else {}
        output = row.output if isinstance(row.output, dict) else {}
        answer = output.get('answer')
        return ClaimedDelivery(
            id=row.id,
            trigger_name=str(payload.get('trigger_name', '')),
            delivery=UUID(str(payload.get('delivery', row.id))),
            agent=row.agent,
            channel=row.channel,
            chat=row.chat_id,
            session_mode=row.session_mode,
            prompt=row.prompt,
            answer=answer if isinstance(answer, str) else None,
            failures=failures,
            account=row.account_id,
        )

    async def renew_lease(self, id: UUID, due: datetime, now: datetime) -> None:
        await self.session.execute(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == id, _AGENT_RUN.c.status == 'running')
            .values(not_before_at=due, updated_at=now),
        )

    async def record_answer(
        self,
        id: UUID,
        answer: str,
        due: datetime,
        now: datetime,
    ) -> None:
        kept = await self.session.scalar(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == id, _AGENT_RUN.c.status == 'running')
            .values(
                output={'answer': answer},
                not_before_at=due,
                attempt_count=0,
                updated_at=now,
            )
            .returning(_AGENT_RUN.c.id),
        )
        # NOTE: cancelled while the turn answered, so it ends now instead of at its lease
        if kept is None:
            await self._finish_cancelled(id, now)
            await self._wake('finished')

    async def mark_notified(self, id: UUID, now: datetime) -> None:
        await self._end(id, 'succeeded', 0, now)

    async def record_failure(
        self,
        id: UUID,
        failures: int,
        now: datetime,
        *,
        max_attempts: int = 3,
    ) -> None:
        if failures >= max_attempts:
            await self._end(id, 'failed', failures, now)
            return
        # NOTE: a cancel while the turn failed wins; the run is not queued again
        requeued = await self.session.scalar(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == id, _AGENT_RUN.c.status == 'running')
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
            await self._end(id, 'cancelled', failures, now)

    async def _end(self, id: UUID, status: str, failures: int, now: datetime) -> None:
        """End a running run as `status`; one cancelled meanwhile stays cancelled."""
        await self.session.execute(
            update(_AGENT_RUN)
            .where(_AGENT_RUN.c.id == id, _AGENT_RUN.c.status == 'running')
            .values(
                status=status,
                attempt_count=failures,
                finished_at=now,
                updated_at=now,
            ),
        )
        await self._finish_cancelled(id, now)
        await self._wake('finished')

    async def _finish_cancelled(self, id: UUID, now: datetime) -> None:
        await self.session.execute(
            update(_AGENT_RUN)
            .where(
                _AGENT_RUN.c.id == id,
                _AGENT_RUN.c.status == 'cancelled',
                _AGENT_RUN.c.finished_at.is_(None),
            )
            .values(finished_at=now, updated_at=now),
        )

    async def _wake(self, signal: str) -> None:
        # NOTE: delivered on commit, so a woken waiter sees the run
        await self.session.execute(select(func.pg_notify(RUN_CHANNEL, signal)))
