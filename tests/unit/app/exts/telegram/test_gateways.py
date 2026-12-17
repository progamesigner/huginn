from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic import SecretStr

from app.contracts.channels import InboundAttachment, InboundMessage
from app.exts.telegram.clients import TelegramClient
from app.exts.telegram.gateways import TelegramGateway
from tests.helpers.clock import FakeClock
from tests.helpers.http import MockHTTP
from tests.helpers.logging import make_logger

_BASE_URL = 'https://api.telegram.org/bottelegram-token'
_FILE_URL = 'https://api.telegram.org/file/bottelegram-token'
_CHAT_ID = 123


def make_client(http: MockHTTP) -> TelegramClient:
    return TelegramClient(
        http=http.manager(),
        bot_token=SecretStr('telegram-token'),
    )


def make_gateway(http: MockHTTP, clock: FakeClock) -> TelegramGateway:
    return TelegramGateway(make_client(http), clock, logger=make_logger())


async def test_fetch_pulls_the_bytes_behind_an_attachment_reference(
    http: MockHTTP,
) -> None:
    http.post(f'{_BASE_URL}/getFile').mock(
        return_value=httpx2.Response(
            200,
            json={
                'ok': True,
                'result': {
                    'file_id': 'photo-file',
                    'file_unique_id': 'photo-unique',
                    'file_size': 5,
                    'file_path': 'photos/file.jpg',
                },
            },
        ),
    )
    http.get(f'{_FILE_URL}/photos/file.jpg').mock(
        return_value=httpx2.Response(200, content=b'\xff\xd8jpeg'),
    )
    attachment = InboundAttachment(
        kind='image',
        mime='image/jpeg',
        reference='photo-file',
        unique='photo-unique',
    )

    content = await make_gateway(http, FakeClock()).fetch(attachment)

    assert content == b'\xff\xd8jpeg'


async def test_base_gateway_requires_the_outbox_for_visible_replies() -> None:
    gateway = TelegramGateway(AsyncMock(), FakeClock(), logger=make_logger())
    message = InboundMessage(
        channel='tg',
        chat='1',
        id='2',
        event='2',
        kind='message',
        text='hi',
    )
    with pytest.raises(NotImplementedError):
        gateway.reply(message)
    with pytest.raises(NotImplementedError):
        await gateway.abandon(message)
