import httpx2
import pytest
from pydantic import SecretStr

from app.features.channels.telegram.repositories import TelegramDeliveryRepository
from tests.helpers.http import MockHTTP

BASE = 'https://api.telegram.org/bottelegram-token'
TOKEN = SecretStr('telegram-token')


@pytest.mark.parametrize(
    ('operation', 'method', 'description', 'accepted'),
    [
        ('edit', 'editMessageText', 'message is not modified', True),
        ('edit', 'editMessageText', "message can't be edited", False),
        ('delete', 'deleteMessage', 'message to delete not found', True),
        ('delete', 'deleteMessage', "message can't be deleted", False),
        ('actions', 'editMessageReplyMarkup', 'message is not modified', True),
    ],
)
async def test_deliverer_understands_idempotent_telegram_mutations(
    http: MockHTTP,
    operation: str,
    method: str,
    description: str,
    accepted: bool,
) -> None:
    route = http.post(f'{BASE}/{method}').mock(
        return_value=httpx2.Response(
            400,
            json={'ok': False, 'description': description},
        ),
    )

    async def invoke() -> None:
        await TelegramDeliveryRepository(http.manager()).send(
            TOKEN,
            operation,
            {'chat_id': '1', 'message_id': '2', 'text': 'updated'},
            30,
        )

    if accepted:
        await invoke()
    else:
        with pytest.raises(httpx2.HTTPStatusError):
            await invoke()
    assert route.call_count == 1


async def test_mutation_receipt_observes_a_short_real_deadline() -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from uuid import uuid4

    from app.contracts.channels import MessageDeliveryUncertainError
    from app.features.channels.telegram.notifier import OutboxNotifier

    outbox = MagicMock()
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def pending(*args: object) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    outbox.receipt = AsyncMock(side_effect=pending)
    with (
        patch(
            'app.features.channels.telegram.notifier._mutation_deadline',
            side_effect=lambda seconds: asyncio.timeout(0.01),
        ) as deadline,
        pytest.raises(MessageDeliveryUncertainError),
    ):
        await asyncio.wait_for(
            OutboxNotifier(MagicMock(), outbox)._mutation_receipt('telegram', uuid4()),
            1,
        )
    deadline.assert_called_once_with(5)
    assert entered.is_set()
    assert cancelled.is_set()
