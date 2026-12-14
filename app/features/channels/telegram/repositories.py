from collections.abc import Sequence
from http import HTTPStatus

import httpx2
from pydantic import SecretStr

from app.contracts.channels import (
    ActionButton,
    MessageDeliveryUncertainError,
    MessageMutationUnavailableError,
    MessageNotSentError,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.exts.telegram.clients import TelegramClient, webhook_url
from lib.http import HTTPClientContract
from lib.temporal import from_epoch

from .entities import WebhookStatus


def _definitely_unsent(error: Exception) -> bool:
    if isinstance(error, httpx2.HTTPStatusError):
        return 400 <= error.response.status_code < 500
    return isinstance(
        error,
        httpx2.ConnectError | httpx2.ConnectTimeout | httpx2.PoolTimeout,
    )


class TelegramMenuRepository:
    http: HTTPClientContract

    def __init__(self, http: HTTPClientContract) -> None:
        self.http = http

    async def publish(
        self,
        token: SecretStr,
        commands: Sequence[tuple[str, str]],
    ) -> bool:
        client = TelegramClient(http=self.http, bot_token=token)

        return await client.set_my_commands(commands)


class TelegramWebhookRepository:
    http: HTTPClientContract

    def __init__(self, http: HTTPClientContract) -> None:
        self.http = http

    async def inspect(self, token: SecretStr) -> WebhookStatus:
        client = TelegramClient(http=self.http, bot_token=token)
        info = await client.get_webhook_info()

        return WebhookStatus(
            url=info.url,
            pending=info.pending_update_count,
            certificate=info.has_custom_certificate,
            allowed=info.allowed_updates,
            connections=info.max_connections,
            failed_at=(
                None
                if info.last_error_date is None
                else from_epoch(info.last_error_date)
            ),
            failure=info.last_error_message,
        )

    async def register(
        self,
        token: SecretStr,
        base_url: str,
        secret_token: SecretStr,
        allowed_updates: Sequence[str],
        drop_pending_updates: bool = False,
    ) -> str:
        client = TelegramClient(http=self.http, bot_token=token)
        url = webhook_url(base_url)
        await client.set_webhook(
            url,
            secret_token,
            allowed_updates,
            drop_pending_updates=drop_pending_updates,
        )

        return url

    async def unregister(
        self,
        token: SecretStr,
        drop_pending_updates: bool = False,
    ) -> bool:
        client = TelegramClient(http=self.http, bot_token=token)

        return await client.delete_webhook(drop_pending_updates=drop_pending_updates)


class TelegramNotifyRepository:
    http: HTTPClientContract

    def __init__(self, http: HTTPClientContract) -> None:
        self.http = http

    async def send(
        self,
        token: SecretStr,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
    ) -> SentMessage | None:
        client = TelegramClient(http=self.http, bot_token=token)
        try:
            sent = await client.send_long_message(chat, text, options=options)
        except Exception as error:
            if _definitely_unsent(error):
                raise MessageNotSentError(
                    'Telegram did not accept the message',
                ) from error
            raise MessageDeliveryUncertainError(
                'Telegram delivery is uncertain',
            ) from error
        return None if sent is None else SentMessage(external_id=str(sent.message_id))

    async def react(
        self,
        token: SecretStr,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        client = TelegramClient(http=self.http, bot_token=token)
        await client.set_message_reaction(chat, message_id, emoji)

    async def send_file(
        self,
        token: SecretStr,
        chat: str,
        artifact: ReplyArtifact,
    ) -> bool:
        client = TelegramClient(http=self.http, bot_token=token)
        return await client.send_artifact(chat, artifact)

    async def set_actions(
        self,
        token: SecretStr,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
    ) -> None:
        client = TelegramClient(http=self.http, bot_token=token)
        try:
            await client.edit_reply_markup(chat, message_id, actions)
        except httpx2.HTTPStatusError as error:
            _mutation_error(error, deleting=False)

    async def edit(
        self,
        token: SecretStr,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
    ) -> None:
        client = TelegramClient(http=self.http, bot_token=token)
        try:
            await client.replace_message(chat, message_id, text, options)
        except httpx2.HTTPStatusError as error:
            _mutation_error(error, deleting=False)

    async def delete(self, token: SecretStr, chat: str, message_id: str) -> None:
        client = TelegramClient(http=self.http, bot_token=token)
        try:
            await client.delete_message(chat, message_id)
        except httpx2.HTTPStatusError as error:
            _mutation_error(error, deleting=True)


def _mutation_error(error: httpx2.HTTPStatusError, *, deleting: bool) -> None:
    if error.response.status_code not in {HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN}:
        raise error
    try:
        description = str(error.response.json().get('description', '')).lower()
    except ValueError:
        description = ''
    if 'message is not modified' in description:
        return
    if deleting and 'message to delete not found' in description:
        return
    raise MessageMutationUnavailableError(
        'Telegram cannot delete this message (48-hour limit, missing access, or unsupported message)'
        if deleting
        else 'Telegram cannot edit this message (too old, missing, invalid content, or missing access)',
    ) from error
