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
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, InteractionSpec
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
        interactions: InteractionServiceContract | None = None,
    ) -> None:
        self.interactions = interactions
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
        decisions = tuple(
            action for action in body.actions if action.kind == 'decision'
        )
        if decisions and self.interactions is not None:
            try:
                interaction, _sent = await self.interactions.create(
                    channel,
                    chat,
                    InteractionSpec(
                        kind='options',
                        prompt=body.text,
                        free_text=False,
                        choices=tuple(
                            Choice(label=action.label, value=action.value)
                            for action in decisions
                        ),
                        links=tuple(
                            action for action in body.actions if action.kind == 'link'
                        ),
                        agent=body.agent,
                        context=body.context,
                        urgency=body.urgency,
                    ),
                    delivery=options,
                )
            except ChannelError, MessageNotSentError:
                if key is not None:
                    await self.store.forget(client.key, key)
                raise
            if interaction.anchor_id is None:
                raise RuntimeError('interaction was created without an anchor')
            receipt = PushedMessage(
                anchor_id=interaction.anchor_id,
                channel=channel,
                chat=chat,
                external_message_id=interaction.external_message_id or '',
            )
            if key is not None:
                await self.store.finish(client.key, key, receipt)
            return receipt, False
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
