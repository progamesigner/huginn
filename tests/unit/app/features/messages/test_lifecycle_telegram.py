import json

import httpx2
import pytest
from pydantic import SecretStr

from app.contracts.channels import (
    ContentBlock,
    MessageMutationTransientError,
    MessageMutationUnavailableError,
    MessageOptions,
)
from app.features.channels.telegram.repositories import TelegramNotifyRepository
from tests.helpers.http import MockHTTP

BASE = 'https://api.telegram.org/bottelegram-token'
TOKEN = SecretStr('telegram-token')


@pytest.mark.parametrize(
    ('method', 'description', 'unavailable'),
    [
        ('edit', 'Bad Request: message is not modified', False),
        ('edit', "Bad Request: message can't be edited", True),
        ('edit', 'Bad Request: message to edit not found', True),
        ('delete', "Bad Request: message can't be deleted for everyone", True),
        ('delete', 'Bad Request: message to delete not found', False),
        ('set_actions', 'Bad Request: message is not modified', False),
        ('set_actions', "Bad Request: message can't be edited", True),
    ],
)
async def test_telegram_mutation_rejections(
    http: MockHTTP,
    method: str,
    description: str,
    unavailable: bool,
) -> None:
    endpoint = {
        'edit': 'editMessageText',
        'delete': 'deleteMessage',
        'set_actions': 'editMessageReplyMarkup',
    }[method]
    route = http.post(f'{BASE}/{endpoint}').mock(
        return_value=httpx2.Response(
            400,
            json={'ok': False, 'description': description},
        ),
    )
    repository = TelegramNotifyRepository(http.manager())

    async def invoke() -> None:
        if method == 'edit':
            await repository.edit(TOKEN, '123', '42', 'updated', MessageOptions())
        elif method == 'delete':
            await repository.delete(TOKEN, '123', '42')
        else:
            await repository.set_actions(TOKEN, '123', '42', ())

    if unavailable:
        with pytest.raises(MessageMutationUnavailableError):
            await invoke()
    else:
        await invoke()
    assert route.call_count == 1


async def test_edit_renders_blocks_and_explicitly_removes_keyboard(
    http: MockHTTP,
) -> None:
    route = http.post(f'{BASE}/editMessageText').mock(
        return_value=httpx2.Response(200, json={'ok': True, 'result': True}),
    )
    await TelegramNotifyRepository(http.manager()).edit(
        TOKEN,
        '123',
        '42',
        '**Merged**',
        MessageOptions(blocks=(ContentBlock(kind='callout', body='Handled'),)),
    )
    body = json.loads(route.calls.last.request.content)
    assert 'Merged' in body['text']
    assert 'Handled' in body['text']
    assert body['reply_markup'] == {'inline_keyboard': []}
    assert body['entities'][0]['type'] == 'bold'


async def test_long_edit_is_refused_before_telegram(http: MockHTTP) -> None:
    route = http.post(f'{BASE}/editMessageText').mock(return_value=httpx2.Response(200))
    with pytest.raises(MessageMutationUnavailableError, match='4096'):
        await TelegramNotifyRepository(http.manager()).edit(
            TOKEN,
            '123',
            '42',
            '🙂' * 2049,
            MessageOptions(),
        )
    assert route.call_count == 0


@pytest.mark.parametrize('status', [429, 500])
@pytest.mark.parametrize('json_body', [True, False])
async def test_transient_errors_are_retryable(
    http: MockHTTP,
    status: int,
    json_body: bool,
) -> None:
    http.post(f'{BASE}/deleteMessage').mock(
        return_value=(
            httpx2.Response(status, json={'ok': False})
            if json_body
            else httpx2.Response(status, text='<html>Try later</html>')
        ),
    )
    with pytest.raises(MessageMutationTransientError):
        await TelegramNotifyRepository(http.manager()).delete(TOKEN, '123', '42')


async def test_forbidden_message_has_clear_status(http: MockHTTP) -> None:
    http.post(f'{BASE}/deleteMessage').mock(
        return_value=httpx2.Response(
            403,
            json={'ok': False, 'description': 'Forbidden'},
        ),
    )
    with pytest.raises(MessageMutationUnavailableError, match='missing access'):
        await TelegramNotifyRepository(http.manager()).delete(TOKEN, '123', '42')


@pytest.mark.parametrize('method', ['edit', 'delete', 'set_actions'])
async def test_mutations_retry_rate_limits(http: MockHTTP, method: str) -> None:
    endpoint = {
        'edit': 'editMessageText',
        'delete': 'deleteMessage',
        'set_actions': 'editMessageReplyMarkup',
    }[method]
    route = http.post(f'{BASE}/{endpoint}').mock(
        responses=[
            httpx2.Response(429, json={'ok': False, 'parameters': {'retry_after': 0}}),
            httpx2.Response(200, json={'ok': True, 'result': True}),
        ],
    )
    repository = TelegramNotifyRepository(http.manager())
    if method == 'edit':
        await repository.edit(TOKEN, '123', '42', 'updated', MessageOptions())
    elif method == 'delete':
        await repository.delete(TOKEN, '123', '42')
    else:
        await repository.set_actions(TOKEN, '123', '42', ())
    assert route.call_count == 2


@pytest.mark.parametrize('method', ['edit', 'delete', 'set_actions'])
async def test_long_rate_limit_returns_transient_without_sleep(
    http: MockHTTP,
    method: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    sleep = AsyncMock()
    monkeypatch.setattr('app.exts.telegram.clients.asyncio.sleep', sleep)
    endpoint = {
        'edit': 'editMessageText',
        'delete': 'deleteMessage',
        'set_actions': 'editMessageReplyMarkup',
    }[method]
    route = http.post(f'{BASE}/{endpoint}').mock(
        return_value=httpx2.Response(
            429,
            json={'ok': False, 'parameters': {'retry_after': 30}},
        ),
    )
    repository = TelegramNotifyRepository(http.manager())

    async def invoke() -> None:
        if method == 'edit':
            await repository.edit(TOKEN, '123', '42', 'updated', MessageOptions())
        elif method == 'delete':
            await repository.delete(TOKEN, '123', '42')
        else:
            await repository.set_actions(TOKEN, '123', '42', ())

    with pytest.raises(MessageMutationTransientError, match='later retry') as caught:
        await invoke()
    assert caught.value.retry_after == 30
    sleep.assert_not_awaited()
    assert route.call_count == 1
