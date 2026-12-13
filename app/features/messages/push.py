import hashlib
import json

from app.contracts.auth import ApiClient
from app.contracts.channels import (
    ChannelNotifierContract,
    MessageNotSentError,
    MessageOptions,
)
from app.features.channels.exceptions import ChannelError
from app.features.conversations.contracts import ConversationAnchorServiceContract
from lib.guid import GUIDContract
from lib.router import RequestValidationError

from .exceptions import ForbiddenAgentError, ForbiddenTargetError
from .push_store import PushStore
from .schemas import PushedMessage, PushMessageRequest


def _target(body: PushMessageRequest, client: ApiClient) -> tuple[str, str]:
    if body.agent is not None and body.agent not in client.agents:
        raise ForbiddenAgentError(f'API key may not target agent {body.agent!r}')
    target = client.messages
    if target is not None:
        if (body.channel is not None and body.channel != target.channel) or (
            body.chat is not None and body.chat != target.chat
        ):
            raise ForbiddenTargetError('API key may not target this channel or chat')
        return target.channel, target.chat
    missing = [name for name in ('channel', 'chat') if getattr(body, name) is None]
    if missing:
        raise RequestValidationError(
            [
                {'type': 'missing', 'loc': ('body', name), 'msg': 'Field required'}
                for name in missing
            ],
        )
    if body.channel is None or body.chat is None:
        raise RuntimeError('push target was not resolved')
    return body.channel, body.chat


class PushMessages:
    notifier: ChannelNotifierContract
    anchors: ConversationAnchorServiceContract
    guid: GUIDContract
    store: PushStore

    def __init__(
        self,
        notifier: ChannelNotifierContract,
        anchors: ConversationAnchorServiceContract,
        guid: GUIDContract,
        store: PushStore,
    ) -> None:
        self.notifier = notifier
        self.anchors = anchors
        self.guid = guid
        self.store = store

    async def send(
        self,
        body: PushMessageRequest,
        client: ApiClient,
        key: str | None,
    ) -> tuple[PushedMessage, bool]:
        channel, chat = _target(body, client)
        options = (
            MessageOptions(
                urgency=body.urgency,
                sensitive=body.sensitive,
                blocks=body.blocks,
                actions=body.actions,
            )
            if body.blocks or body.actions or body.urgency != 'normal' or body.sensitive
            else None
        )
        if key is not None:
            canonical = json.dumps(
                body.model_dump(mode='json'),
                sort_keys=True,
                separators=(',', ':'),
            )
            fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
            receipt = await self.store.reserve(client.key, key, fingerprint)
            if receipt is not None:
                return receipt, True
        try:
            sent = await self.notifier.notify(channel, chat, body.text, options=options)
        except MessageNotSentError, ChannelError:
            if key is not None:
                await self.store.forget(client.key, key)
            raise
        external_id = (
            sent.external_id if sent is not None else f'push:{self.guid.generate()}'
        )
        anchor_id = await self.anchors.record(
            channel,
            chat,
            external_id,
            'external_push',
            agent=body.agent,
            context=body.context,
        )
        receipt = PushedMessage(
            anchor_id=anchor_id,
            channel=channel,
            chat=chat,
            external_message_id=external_id,
        )
        if key is not None:
            await self.store.finish(client.key, key, receipt)
        return receipt, False
