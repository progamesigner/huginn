import asyncio
import math
from collections.abc import Mapping, Sequence
from typing import TypedDict

import httpx2
from pydantic import JsonValue, SecretStr, TypeAdapter

from app.contracts.channels import (
    ATTACHMENT_LIMITS,
)
from lib.http import HTTPClientContract

from .exceptions import MediaTooLargeError, MediaUnavailableError
from .types import (
    WEBHOOK,
    BotCommand,
    File,
    TelegramResponse,
    WebhookInfo,
)

MAX_ATTEMPTS = 3
CONNECT_TIMEOUT_S = 10.0

type Multipart = dict[str, tuple[str, bytes, str]]


def webhook_url(base_url: str) -> str:
    return f'{base_url.rstrip("/")}{WEBHOOK.path}'


# NOTE: httpx2's message names the full url, which carries the bot token
def _checked(response: httpx2.Response, path: str) -> httpx2.Response:
    try:
        return response.raise_for_status()
    except httpx2.HTTPStatusError as error:
        raise httpx2.HTTPStatusError(
            f'telegram answered {response.status_code} to {path}',
            request=error.request,
            response=error.response,
        ) from None


class _RequestOptions(TypedDict, total=False):
    timeout: httpx2.Timeout


class TelegramClient:
    http: HTTPClientContract
    base_url: str
    file_url: str

    def __init__(self, http: HTTPClientContract, bot_token: SecretStr) -> None:
        token = bot_token.get_secret_value()
        self.base_url = f'https://api.telegram.org/bot{token}'
        self.file_url = f'https://api.telegram.org/file/bot{token}'
        self.http = http

    async def delete_webhook(self, drop_pending_updates: bool = False) -> bool:
        return await self._post(
            'deleteWebhook',
            {'drop_pending_updates': drop_pending_updates},
            bool,
        )

    async def download_file(self, file_path: str) -> bytes:
        return await self._request(self.file_url, file_path)

    async def fetch_file(
        self,
        file_id: str,
        limit: int = ATTACHMENT_LIMITS['image'],
    ) -> bytes:
        file = await self.get_file(file_id)
        if file.file_path is None:
            raise MediaUnavailableError(f'telegram file {file_id} has no download path')

        if file.file_size is not None and file.file_size > limit:
            raise MediaTooLargeError(
                f'telegram file {file_id} is {file.file_size} bytes, over {limit}',
            )

        content = await self.download_file(file.file_path)
        if len(content) > limit:
            raise MediaTooLargeError(
                f'telegram file {file_id} downloaded {len(content)} bytes,'
                f' over {limit}',
            )

        return content

    async def get_file(self, file_id: str) -> File:
        return await self._post('getFile', {'file_id': file_id}, File)

    async def get_webhook_info(self) -> WebhookInfo:
        return await self._post('getWebhookInfo', {}, WebhookInfo)

    async def send_chat_action(
        self,
        chat_id: int | str,
        action: str,
        thread: int | None = None,
    ) -> bool:
        return await self._post(
            'sendChatAction',
            {
                'chat_id': chat_id,
                'action': action,
                **({} if thread is None else {'message_thread_id': thread}),
            },
            bool,
        )

    # NOTE: a draft is an ephemeral preview that only private chats show; the reply

    async def set_my_commands(
        self,
        commands: Sequence[tuple[str, str]],
        *,
        scope: Mapping[str, JsonValue] | None = None,
        language: str = '',
    ) -> bool:
        menu = [
            BotCommand(command=name, description=description)
            for name, description in commands
        ]
        return await self._post(
            'setMyCommands',
            {
                'commands': [entry.model_dump() for entry in menu],
                **({'scope': dict(scope)} if scope is not None else {}),
                **({'language_code': language} if language else {}),
            },
            bool,
        )

    async def delete_my_commands(
        self,
        *,
        scope: Mapping[str, JsonValue],
        language: str = '',
    ) -> bool:
        return await self._post(
            'deleteMyCommands',
            {'scope': dict(scope), **({'language_code': language} if language else {})},
            bool,
        )

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> bool:
        return await self._post(
            'answerCallbackQuery',
            {
                'callback_query_id': callback_query_id,
                **(
                    {'text': text, 'show_alert': show_alert} if text is not None else {}
                ),
            },
            bool,
        )

    async def set_webhook(
        self,
        url: str,
        secret_token: SecretStr,
        allowed_updates: Sequence[str],
        drop_pending_updates: bool = False,
    ) -> bool:
        return await self._post(
            'setWebhook',
            {
                'url': url,
                'secret_token': secret_token.get_secret_value(),
                'allowed_updates': list(allowed_updates),
                'drop_pending_updates': drop_pending_updates,
            },
            bool,
        )

    async def _post[T](
        self,
        method: str,
        payload: dict[str, JsonValue],
        result: type[T],
        *,
        attempts: int = MAX_ATTEMPTS,
    ) -> T:
        response = await self._request(
            self.base_url,
            method,
            payload,
            attempts=attempts,
        )
        parsed = TelegramResponse.model_validate_json(response)
        return TypeAdapter(result).validate_python(parsed.result)

    async def _request(
        self,
        base_url: str,
        path: str,
        payload: dict[str, JsonValue] | None = None,
        *,
        files: Multipart | None = None,
        attempts: int = MAX_ATTEMPTS,
        request_timeout_s: float | None = None,
    ) -> bytes:
        async with self.http.connect(base_url) as client:
            # NOTE: a connect stall must fail as ConnectTimeout, before the caller's deadline
            timeout = (
                httpx2.Timeout(
                    request_timeout_s,
                    connect=min(CONNECT_TIMEOUT_S, request_timeout_s),
                )
                if request_timeout_s is not None
                else None
            )
            request_options = (
                _RequestOptions(timeout=timeout)
                if timeout is not None
                else _RequestOptions()
            )
            for attempt in range(attempts):
                if files is not None:
                    response = await client.post(
                        path,
                        data=payload,
                        files=files,
                        **request_options,
                    )
                elif payload is not None:
                    response = await client.post(
                        path,
                        json=payload,
                        **request_options,
                    )
                else:
                    if timeout is None:
                        response = await client.get(path)
                    else:
                        response = await client.get(path, timeout=timeout)
                delay = None
                if response.status_code == 429:
                    try:
                        parameters = response.json().get('parameters', {})
                    except ValueError:
                        parameters = {}
                    if isinstance(parameters, dict):
                        value = parameters.get('retry_after')
                        if isinstance(value, (int, float)) and math.isfinite(value):
                            delay = max(0, value)
                if (
                    response.status_code == 429 or response.status_code >= 500
                ) and attempt + 1 < attempts:
                    retry_after = 2**attempt if delay is None else delay
                    await asyncio.sleep(float(retry_after))
                    continue
                return _checked(response, path).content
        raise RuntimeError('telegram request exhausted retries')
