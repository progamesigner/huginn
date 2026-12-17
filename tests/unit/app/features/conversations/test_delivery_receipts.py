from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.features.conversations.repositories.delivery import DeliveryRepository
from tests.unit.app.features.conversations.test_delivery_worker import claim


@pytest.mark.parametrize(
    ('states', 'expected'),
    [
        (['pending'], 'pending'),
        (['sending'], 'pending'),
        (['sent'], 'sent'),
        (['sent', 'pending'], 'pending'),
        (['sent', 'failed'], 'failed'),
    ],
)
async def test_receipt_folds_all_parts(states: list[str], expected: str) -> None:
    repository = DeliveryRepository(MagicMock(), MagicMock())
    repository.for_event = AsyncMock(
        return_value=tuple(
            claim().model_copy(
                update={
                    'status': state,
                    'external_message_id': '7' if state == 'sent' else None,
                },
            )
            for state in states
        ),
    )
    receipt = await repository.receipt_status(uuid4())
    assert receipt.status == expected
    assert receipt.external_message_id == (
        '7' if 'sent' in states and expected != 'pending' else None
    )
