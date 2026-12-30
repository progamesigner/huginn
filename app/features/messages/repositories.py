from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lib.guid import GUIDManager

from .event_schemas import EventReceipt
from .exceptions import (
    IdempotencyFailedError,
    IdempotencyInProgressError,
    IdempotencyMismatchError,
)
from .receipts import MessageReceipts
from .schemas import PushedMessage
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
    ) -> PushedMessage | EventReceipt | None:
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
                    created_at=now,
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
        receipt = await self._receipt(record, fingerprint)
        record.receipt = receipt.model_dump(mode='json')
        return receipt

    async def lookup(
        self,
        api_key: str,
        key: str,
        fingerprint: str,
    ) -> PushedMessage | EventReceipt | None:
        record = await self.session.scalar(
            select(PushRecord).where(
                PushRecord.api_key == api_key,
                PushRecord.idempotency_key == key,
            ),
        )
        return None if record is None else await self._receipt(record, fingerprint)

    async def _receipt(
        self,
        record: PushRecord,
        fingerprint: str,
    ) -> PushedMessage | EventReceipt:
        if record.request_hash != fingerprint:
            raise IdempotencyMismatchError(
                'This Idempotency-Key was used with a different request',
            )
        if record.status == 'failed':
            raise IdempotencyFailedError(
                'The previous delivery failed; use a new Idempotency-Key',
            )
        if record.receipt is None:
            raise IdempotencyInProgressError(
                'Delivery of this Idempotency-Key is still pending',
            )
        receipt = (
            EventReceipt.model_validate(record.receipt)
            if isinstance(record.receipt, dict) and record.receipt.get('version') == 1
            else PushedMessage.model_validate(record.receipt)
        )
        receipt = await MessageReceipts(GUIDManager()).refresh(
            self.session,
            receipt,
        )
        return receipt

    async def finish(
        self,
        api_key: str,
        key: str,
        receipt: PushedMessage | EventReceipt,
        now: datetime,
    ) -> None:
        receipt = await MessageReceipts(GUIDManager()).refresh(
            self.session,
            receipt,
        )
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
