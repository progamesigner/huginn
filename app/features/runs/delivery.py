from typing import override
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunDeliveryContract

from .sources.sqlalchemy import AgentRunRecord


class RunDelivery(RunDeliveryContract):
    @override
    async def status(self, session: AsyncSession, run: UUID) -> str | None:
        return await session.scalar(
            select(AgentRunRecord.status).where(AgentRunRecord.id == run),
        )
