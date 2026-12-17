import httpx2
import pytest
from pydantic import SecretStr

from app.features.channels.telegram.repositories import TelegramDeliveryRepository
from tests.helpers.http import MockHTTP


@pytest.mark.parametrize('status', [400, 403, 429, 500, 502])
async def test_transport_leaves_retries_to_the_worker(
    http: MockHTTP,
    status: int,
) -> None:
    route = http.post('https://api.telegram.org/bottoken/sendMessage').mock(
        return_value=httpx2.Response(status, json={'ok': False}),
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await TelegramDeliveryRepository(http.manager()).send(
            SecretStr('token'),
            'message',
            {'chat_id': '42', 'text': 'hello'},
            30,
        )
    assert route.call_count == 1
