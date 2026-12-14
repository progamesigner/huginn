from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .exceptions import IdempotencyInProgressError, IdempotencyMismatchError
from .schemas import MutationResult, PushedMessage
from .sources.sqlalchemy import PushRecord


class PushRepository:
    session: AsyncSession

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def reserve(
        self,
        identifier: UUID,
        api_key: str,
        key: str,
        fingerprint: str,
        now: datetime,
    ) -> PushedMessage | MutationResult | None:
        while True:
            inserted = await self.session.scalar(
                insert(PushRecord)
                .values(
                    id=identifier,
                    api_key=api_key,
                    idempotency_key=key,
                    request_hash=fingerprint,
                    status='pending',
                    receipt=None,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=['api_key', 'idempotency_key'])
                .returning(PushRecord.id),
            )
            if inserted is not None:
                return None
            record = (
                await self.session.scalars(
                    select(PushRecord).where(
                        PushRecord.api_key == api_key,
                        PushRecord.idempotency_key == key,
                    ),
                )
            ).one_or_none()
            if record is not None:
                break
        if record.request_hash != fingerprint:
            raise IdempotencyMismatchError(
                'This Idempotency-Key was used with a different request',
            )
        if record.receipt is None:
            raise IdempotencyInProgressError(
                'Delivery of this Idempotency-Key is still pending',
            )
        return (
            MutationResult.model_validate(record.receipt)
            if isinstance(record.receipt, dict) and 'status' in record.receipt
            else PushedMessage.model_validate(record.receipt)
        )

    async def finish(
        self,
        api_key: str,
        key: str,
        receipt: PushedMessage | MutationResult,
        now: datetime,
    ) -> None:
        await self.session.execute(
            update(PushRecord)
            .where(
                PushRecord.api_key == api_key,
                PushRecord.idempotency_key == key,
            )
            .values(
                status='sent',
                receipt=receipt.model_dump(mode='json'),
                updated_at=now,
            ),
        )

    async def forget(self, api_key: str, key: str) -> None:
        await self.session.execute(
            delete(PushRecord).where(
                PushRecord.api_key == api_key,
                PushRecord.idempotency_key == key,
            ),
        )

    async def prune(self, before: datetime) -> None:
        await self.session.execute(
            delete(PushRecord).where(PushRecord.updated_at < before),
        )
