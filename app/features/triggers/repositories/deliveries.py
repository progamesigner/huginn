from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.triggers.config import TriggerConfig
from app.features.triggers.sources.sqlalchemy import TriggerDelivery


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


class DeliveryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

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
        await self.session.execute(
            insert(TriggerDelivery)
            .values(
                id=id,
                trigger_name=trigger_name,
                delivery=delivery,
                digest=digest,
                agent=target.agent,
                channel=target.channel,
                chat=target.chat,
                session_mode=target.session,
                prompt=prompt,
                due=now,
                failures=0,
            )
            .on_conflict_do_nothing(),
        )

    async def claim_due(
        self,
        now: datetime,
        lease: timedelta,
    ) -> ClaimedDelivery | None:
        row = await self.session.scalar(
            select(TriggerDelivery)
            .where(TriggerDelivery.due <= now)
            .order_by(TriggerDelivery.due, TriggerDelivery.id)
            .limit(1)
            .with_for_update(skip_locked=True),
        )
        if row is None:
            return None
        # NOTE: lease the delivery before committing so no DB transaction stays open during LLM work
        row.due = now + lease
        return ClaimedDelivery(
            id=row.id,
            trigger_name=row.trigger_name,
            delivery=row.delivery,
            agent=row.agent,
            channel=row.channel,
            chat=row.chat,
            session_mode=row.session_mode,
            prompt=row.prompt,
            answer=row.answer,
            failures=row.failures,
        )

    async def renew_lease(self, id: UUID, due: datetime) -> None:
        await self.session.execute(
            update(TriggerDelivery)
            .where(TriggerDelivery.id == id, TriggerDelivery.due.is_not(None))
            .values(due=due),
        )

    async def record_answer(
        self,
        id: UUID,
        answer: str,
        due: datetime,
    ) -> None:
        await self.session.execute(
            update(TriggerDelivery)
            .where(TriggerDelivery.id == id)
            .values(answer=answer, due=due, failures=0),
        )

    async def mark_notified(self, id: UUID) -> None:
        await self.session.execute(
            update(TriggerDelivery)
            .where(TriggerDelivery.id == id)
            .values(due=None, failures=0),
        )

    async def record_failure(
        self,
        id: UUID,
        failures: int,
        now: datetime,
        *,
        max_attempts: int = 3,
    ) -> None:
        next_due = (
            now + timedelta(seconds=30 * failures) if failures < max_attempts else None
        )
        await self.session.execute(
            update(TriggerDelivery)
            .where(TriggerDelivery.id == id)
            .values(failures=failures, due=next_due),
        )
