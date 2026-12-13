import httpx2
import pytest
from pydantic import SecretStr

from app.contracts.channels import MessageDeliveryUncertainError, MessageNotSentError
from app.features.channels.telegram.repositories import TelegramNotifyRepository
from tests.helpers.http import MockHTTP

_URL = 'https://api.telegram.org/bottoken/sendMessage'
_MESSAGE = {
    'message_id': 7,
    'date': 1721600000,
    'chat': {'id': 123, 'type': 'private'},
    'text': 'hello',
}


@pytest.mark.parametrize(
    ('failure', 'safe'),
    [
        (httpx2.ConnectError('connection refused'), True),
        (httpx2.ConnectTimeout('connect timeout'), True),
        (httpx2.PoolTimeout('pool timeout'), True),
        (httpx2.ReadTimeout('response lost'), False),
        (httpx2.ReadError('connection reset'), False),
        (httpx2.WriteError('write interrupted'), False),
        (httpx2.WriteTimeout('write timeout'), False),
        (httpx2.RemoteProtocolError('response interrupted'), False),
    ],
)
async def test_transport_failure_controls_retry_safety(
    http: MockHTTP,
    failure: Exception,
    safe: bool,
) -> None:
    http.post(_URL).mock(error=failure)
    repository = TelegramNotifyRepository(http.manager())
    with pytest.raises(MessageNotSentError if safe else MessageDeliveryUncertainError):
        await repository.send(SecretStr('token'), '123', 'hello')


@pytest.mark.parametrize('status', [400, 401, 403, 404, 429])
async def test_clear_rejection_releases_key(http: MockHTTP, status: int) -> None:
    http.post(_URL).mock(
        return_value=httpx2.Response(
            status,
            json={'ok': False, 'parameters': {'retry_after': 0}},
        ),
    )
    with pytest.raises(MessageNotSentError):
        await TelegramNotifyRepository(http.manager()).send(
            SecretStr('token'),
            '123',
            'plain',
        )


@pytest.mark.parametrize(
    'failure',
    [
        httpx2.ReadTimeout('response lost'),
        httpx2.ConnectError('connection refused'),
        httpx2.Response(403),
    ],
)
async def test_partial_delivery_never_releases_key(
    http: MockHTTP,
    failure: Exception | httpx2.Response,
) -> None:
    http.post(_URL).mock(
        responses=[
            httpx2.Response(200, json={'ok': True, 'result': _MESSAGE}),
            failure,
        ],
    )
    with pytest.raises(MessageDeliveryUncertainError):
        await TelegramNotifyRepository(http.manager()).send(
            SecretStr('token'),
            '123',
            'x' * 5000,
        )
