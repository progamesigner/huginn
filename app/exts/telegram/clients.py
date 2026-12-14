import asyncio
import math
from collections.abc import Mapping, Sequence
from functools import partial

import httpx2
from pydantic import JsonValue, SecretStr, TypeAdapter

from app.contracts.channels import (
    ATTACHMENT_LIMITS,
    DECISION_DONE,
    ActionButton,
    MessageMutationTransientError,
    MessageMutationUnavailableError,
    MessageOptions,
    ReplyArtifact,
)
from app.core.rendering import build_telegram_reply_markup
from lib.http import HTTPClientContract

from .exceptions import MediaTooLargeError, MediaUnavailableError, PartialMessageError
from .rendering import render_message
from .types import (
    MESSAGE,
    WEBHOOK,
    BotCommand,
    File,
    Message,
    MessageEntity,
    ReactionTypeEmoji,
    TelegramResponse,
    Upload,
    WebhookInfo,
    select_upload,
    split,
    upload_limit,
)

MAX_ATTEMPTS = 3
_UPLOAD_METHODS = {
    'audio': 'sendAudio',
    'document': 'sendDocument',
    'photo': 'sendPhoto',
    'video': 'sendVideo',
    'voice': 'sendVoice',
}

type Multipart = dict[str, tuple[str, bytes, str]]


def retry_after(error: httpx2.HTTPStatusError) -> float | None:
    if error.response.status_code != 429:
        return None

    try:
        parameters = error.response.json().get('parameters', {})
    except ValueError:
        return None

    value = parameters.get('retry_after') if isinstance(parameters, dict) else None
    return float(value) if isinstance(value, int | float) else None


def webhook_url(base_url: str) -> str:
    return f'{base_url.rstrip("/")}{WEBHOOK.path}'


def _formatting(entities: Sequence[MessageEntity]) -> dict[str, JsonValue]:
    if not entities:
        return {}

    return {'entities': [entity.model_dump(exclude_none=True) for entity in entities]}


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

    async def replace_message(
        self,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
    ) -> None:
        rendered, entities = render_message(text, options.blocks)
        if len(rendered.encode('utf-16-le')) // 2 > 4096:
            raise MessageMutationUnavailableError(
                'edited message exceeds Telegram 4096-character limit',
            )
        markup = build_telegram_reply_markup(options.actions)
        await self._request(
            self.base_url,
            'editMessageText',
            {
                'chat_id': chat,
                'message_id': message_id,
                'text': rendered,
                **_formatting(entities),
                'reply_markup': markup or {'inline_keyboard': []},
            },
            max_retry_delay=5,
        )

    async def delete_message(self, chat: str, message_id: str) -> None:
        await self._request(
            self.base_url,
            'deleteMessage',
            {'chat_id': chat, 'message_id': message_id},
            max_retry_delay=5,
        )

    async def download_file(self, file_path: str) -> bytes:
        return await self._request(self.file_url, file_path)

    async def edit_message_text(
        self,
        chat_id: int | str,
        message_id: int,
        text: str,
        entities: Sequence[MessageEntity] = (),
        *,
        attempts: int = MAX_ATTEMPTS,
    ) -> Message:
        return await self._post(
            'editMessageText',
            {
                'chat_id': chat_id,
                'message_id': message_id,
                'text': text,
                **_formatting(entities),
            },
            Message,
            attempts=attempts,
        )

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

    async def send_chat_action(self, chat_id: int | str, action: str) -> bool:
        return await self._post(
            'sendChatAction',
            {'chat_id': chat_id, 'action': action},
            bool,
        )

    async def send_file(
        self,
        chat_id: int | str,
        upload: Upload,
        name: str,
        data: bytes,
        mime: str,
    ) -> Message:
        response = await self._request(
            self.base_url,
            _UPLOAD_METHODS[upload],
            {'chat_id': str(chat_id)},
            files={upload: (name, data, mime)},
        )
        parsed = TelegramResponse.model_validate_json(response)
        return Message.model_validate(parsed.result)

    async def send_artifact(self, chat_id: int | str, artifact: ReplyArtifact) -> bool:
        """Send a file as the upload its kind fits; False when it is over that limit."""
        upload = select_upload(artifact.kind, artifact.mime)
        if artifact.size > upload_limit(upload):
            return False
        name = artifact.name or artifact.kind
        await self.send_file(chat_id, upload, name, artifact.data, artifact.mime)
        return True

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        entities: Sequence[MessageEntity] = (),
        *,
        parse_mode: str | None = None,
        reply_markup: Mapping[str, JsonValue] | None = None,
        disable_notification: bool = False,
        protect_content: bool = False,
        reply_to_message_id: int | str | None = None,
        attempts: int = MAX_ATTEMPTS,
    ) -> Message:
        payload = dict[str, JsonValue](
            {
                'chat_id': chat_id,
                'text': text,
                **_formatting(entities),
            },
        )
        if parse_mode is not None:
            payload['parse_mode'] = parse_mode
        if reply_markup is not None:
            payload['reply_markup'] = dict(reply_markup)
        if disable_notification:
            payload['disable_notification'] = True
        if protect_content:
            payload['protect_content'] = True
        if reply_to_message_id is not None:
            payload['reply_parameters'] = {'message_id': int(reply_to_message_id)}
        return await self._post(
            'sendMessage',
            payload,
            Message,
            attempts=attempts,
        )

    async def send_long_message(
        self,
        chat_id: int | str,
        text: str,
        options: MessageOptions | None = None,
    ) -> Message | None:
        limit = MESSAGE.length_limit
        disable_notification = options is not None and options.urgency == 'silent'
        protect_content = options is not None and options.sensitive
        reply_to = options.reply_to if options is not None else None
        reply_markup = (
            build_telegram_reply_markup(options.actions)
            if options is not None and options.actions
            else None
        )
        rendered, entities = render_message(
            text,
            options.blocks if options is not None else (),
        )
        if not rendered:
            return None
        chunks = split(rendered, entities, limit)
        last = None
        for index, (chunk, entities) in enumerate(chunks):
            is_last = index == len(chunks) - 1
            send = partial(
                self.send_message,
                chat_id,
                chunk,
                reply_markup=reply_markup if is_last else None,
                disable_notification=disable_notification,
                protect_content=protect_content,
                reply_to_message_id=reply_to if index == 0 else None,
            )
            try:
                try:
                    sent = await send(entities)
                except httpx2.HTTPStatusError as error:
                    # NOTE: telegram validates entities itself
                    if not entities or error.response.status_code != 400:
                        raise
                    sent = await send()
            except Exception as error:
                if last is not None:
                    raise PartialMessageError(
                        'Telegram sent only part of the message',
                    ) from error
                raise
            last = sent
        return last

    # NOTE: a draft is an ephemeral preview that only private chats show; the reply
    # still has to go out through `send_message` to stay in the chat
    async def send_message_draft(
        self,
        chat_id: int | str,
        draft_id: int,
        text: str,
        entities: Sequence[MessageEntity] = (),
        *,
        attempts: int = MAX_ATTEMPTS,
    ) -> bool:
        return await self._post(
            'sendMessageDraft',
            {
                'chat_id': chat_id,
                'draft_id': draft_id,
                'text': text,
                **_formatting(entities),
            },
            bool,
            attempts=attempts,
        )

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

    async def set_message_reaction(
        self,
        chat_id: int | str,
        message_id: int | str,
        emoji: str,
    ) -> bool:
        reaction = ReactionTypeEmoji(emoji=emoji)
        return await self._post(
            'setMessageReaction',
            {
                'chat_id': chat_id,
                'message_id': message_id,
                'reaction': [reaction.model_dump()],
            },
            bool,
        )

    async def mark_decision(
        self,
        chat_id: int | str,
        message_id: int | str,
        label: str,
    ) -> None:
        await self._request(
            self.base_url,
            'editMessageReplyMarkup',
            {
                'chat_id': chat_id,
                'message_id': message_id,
                'reply_markup': {
                    'inline_keyboard': [
                        [{'text': f'✓ {label}', 'callback_data': DECISION_DONE}],
                    ],
                },
            },
            attempts=1,
        )

    async def edit_reply_markup(
        self,
        chat_id: int | str,
        message_id: int | str,
        actions: Sequence[ActionButton],
    ) -> None:
        # NOTE: without reply_markup telegram removes the whole keyboard
        markup = build_telegram_reply_markup(actions)
        await self._request(
            self.base_url,
            'editMessageReplyMarkup',
            {
                'chat_id': chat_id,
                'message_id': message_id,
                **({'reply_markup': markup} if markup is not None else {}),
            },
            max_retry_delay=5,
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
        max_retry_delay: float | None = None,
    ) -> bytes:
        async with self.http.connect(base_url) as client:
            for attempt in range(attempts):
                try:
                    if files is not None:
                        response = await client.post(path, data=payload, files=files)
                    elif payload is not None:
                        response = await client.post(path, json=payload)
                    else:
                        response = await client.get(path)
                except (httpx2.RequestError, TimeoutError) as error:
                    if max_retry_delay is not None:
                        raise MessageMutationTransientError(
                            'Telegram mutation failed; retry later',
                        ) from error
                    raise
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
                    max_retry_delay is not None
                    and (response.status_code == 429 or response.status_code >= 500)
                    and (
                        attempt + 1 == attempts
                        or (delay is not None and float(delay) > max_retry_delay)
                    )
                ):
                    raise MessageMutationTransientError(
                        'Telegram mutation requires a later retry',
                        retry_after=float(delay) if delay is not None else 1,
                    )
                if (
                    response.status_code == 429 or response.status_code >= 500
                ) and attempt + 1 < attempts:
                    retry_after = 2**attempt if delay is None else delay
                    if (
                        max_retry_delay is not None
                        and float(retry_after) > max_retry_delay
                    ):
                        raise MessageMutationTransientError(
                            'Telegram mutation requires a later retry',
                            retry_after=float(retry_after),
                        )
                    await asyncio.sleep(float(retry_after))
                    continue
                return _checked(response, path).content
        raise RuntimeError('telegram request exhausted retries')
