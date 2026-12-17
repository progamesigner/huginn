from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.features.conversations.delivery import DeliveryReceipt
from app.features.messages.event_schemas import DeliveryReceipt as EventDeliveryReceipt
from app.features.messages.receipts import MessageReceipts
from app.features.messages.sources.sqlalchemy import PushRecord
from tests.unit.app.features.messages.test_event_writes import saved_receipt


async def test_late_permanent_refusal_rewrites_saved_pending_receipt() -> None:
    root, event = uuid4(), uuid4()
    record = PushRecord(
        api_key='events:v1:namespace',
        receipt=saved_receipt()
        .model_copy(
            update={
                'receipt': EventDeliveryReceipt(
                    anchor_id=root,
                    operation='retraction',
                    status='committed_delivery_pending',
                    delivery_event_id=event,
                    delivery_status='pending',
                ),
            },
        )
        .model_dump(mode='json'),
    )
    session = MagicMock()
    session.scalars = AsyncMock(return_value=(record,))
    repository = MagicMock()
    repository.receipt_status = AsyncMock(return_value=DeliveryReceipt(status='failed'))
    with patch(
        'app.features.messages.receipts.DeliveryRepository',
        return_value=repository,
    ):
        await MessageReceipts(MagicMock()).settled(session, event)
    assert isinstance(record.receipt, dict)
    current = record.receipt['receipt']
    assert isinstance(current, dict)
    assert current['status'] == 'committed_delivery_failed'
    assert current['delivery_status'] == 'failed'


async def test_delivery_settlement_always_scans_receipt_cache() -> None:
    session = MagicMock()
    session.scalars = AsyncMock(return_value=())
    repository = MagicMock()
    with patch(
        'app.features.messages.receipts.DeliveryRepository',
        return_value=repository,
    ):
        await MessageReceipts(MagicMock()).settled(session, uuid4())
    session.scalars.assert_awaited_once()


async def test_retired_mutation_receipt_does_not_block_outbox_settlement() -> None:
    payload = {
        'anchor_id': str(uuid4()),
        'delivery_event_id': str(uuid4()),
        'delivery_status': 'pending',
        'status': 'committed_delivery_pending',
        'detail': None,
        'interaction_id': None,
    }
    record = PushRecord(api_key='lifecycle:delete:retired:key', receipt=payload)
    session = MagicMock()
    session.scalars = AsyncMock(return_value=(record,))
    await MessageReceipts(MagicMock()).settled(session, uuid4())
    assert record.receipt == payload
