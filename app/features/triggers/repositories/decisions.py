from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.triggers.sources.sqlalchemy import TriggerDecisionRecord
from lib.decision import ChoiceAnswer


class DecisionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def exists(self, name: str, key: str) -> bool:
        return (
            await self.session.scalar(
                select(TriggerDecisionRecord.id).where(
                    TriggerDecisionRecord.trigger_name == name,
                    TriggerDecisionRecord.idempotency_key == key,
                ),
            )
            is not None
        )

    async def save(
        self,
        id: UUID,
        name: str,
        key: str,
        correlation: dict[str, JsonValue],
        answer: ChoiceAnswer,
        model: str,
        now: datetime,
    ) -> None:
        await self.session.execute(
            insert(TriggerDecisionRecord)
            .values(
                id=id,
                trigger_name=name,
                idempotency_key=key,
                correlation=correlation,
                choice=answer.choice,
                confidence=answer.confidence,
                probabilities=dict(answer.probabilities),
                model=model,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=['trigger_name', 'idempotency_key']),
        )
