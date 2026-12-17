from typing import override
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import DeliveryReceiptContract
from app.features.conversations.providers import DeliveryRepository
from lib.guid import GUIDContract

from .event_schemas import EventReceipt
from .schemas import PushedMessage
from .sources.sqlalchemy import PushRecord


class MessageReceipts(DeliveryReceiptContract):
    def __init__(self, guid: GUIDContract) -> None:
        self.guid = guid

    async def refresh(
        self,
        session: AsyncSession,
        receipt: PushedMessage | EventReceipt,
    ) -> PushedMessage | EventReceipt:
        if isinstance(receipt, EventReceipt):
            if receipt.receipt is None:
                return receipt
            original = receipt.receipt
            delivery = await DeliveryRepository(session, self.guid).receipt_status(
                original.delivery_event_id,
            )
            status = original.status
            if status != 'unchanged' and original.operation != 'message':
                status = (
                    'committed_delivery_pending'
                    if delivery.status == 'pending'
                    else 'committed_delivery_failed'
                    if delivery.status == 'failed'
                    else {
                        'revision': 'updated',
                        'retraction': 'deleted',
                        'reaction': 'updated',
                        'cancellation': 'cancelled',
                    }[original.operation]
                )
            return receipt.model_copy(
                update={
                    'receipt': original.model_copy(
                        update={
                            'delivery_status': delivery.status,
                            'external_message_id': delivery.external_message_id,
                            'status': status,
                        },
                    ),
                },
            )
        event = receipt.delivery_event_id
        if event is None:
            return receipt
        delivery = await DeliveryRepository(session, self.guid).receipt_status(event)
        values = {'delivery_status': delivery.status}
        values['external_message_id'] = delivery.external_message_id
        return receipt.model_copy(update=values)

    @override
    async def settled(self, session: AsyncSession, event: UUID) -> None:
        records = await session.scalars(
            select(PushRecord)
            .where(
                or_(
                    PushRecord.receipt['delivery_event_id'].as_string() == str(event),
                    PushRecord.receipt['receipt']['delivery_event_id'].as_string()
                    == str(event),
                ),
            )
            .with_for_update(key_share=True),
        )
        for record in records:
            payload = record.receipt
            if not isinstance(payload, dict):
                continue
            if payload.get('version') != 1 and 'status' in payload:
                continue
            receipt = (
                EventReceipt.model_validate(payload)
                if payload.get('version') == 1
                else PushedMessage.model_validate(payload)
            )
            record.receipt = (await self.refresh(session, receipt)).model_dump(
                mode='json',
            )
