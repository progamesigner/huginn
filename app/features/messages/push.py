import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping

from pydantic import JsonValue, ValidationError

from app.contracts.auth import ApiClient
from app.contracts.channels import (
    ChannelNotifierContract,
    MessageNotSentError,
    MessageOptions,
)
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TranscriptServiceContract
from app.features.channels.config import CHANNELS
from app.features.channels.exceptions import ChannelError
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.entities import PUSHED_AGENT
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, Interaction, InteractionSpec
from lib.guid import GUIDContract
from lib.observability import Logger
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


async def remember_push(
    transcripts: Callable[[], TranscriptServiceContract | None],
    logger: Logger | None,
    channel: str,
    chat: str,
    source: str,
    agent: str | None,
    text: str,
    context: Mapping[str, JsonValue],
    *,
    sensitive: bool = False,
) -> None:
    job = context.get('job')
    label = f'{source} · job={job}' if isinstance(job, str) else source
    note = f'[Pushed by {label}]' if sensitive else f'[Pushed by {label}]\n{text}'
    try:
        if (store := transcripts()) is not None:
            await store.record(channel, chat, agent or PUSHED_AGENT, (), note)
    except Exception:
        # NOTE: the message is already out; failing here would make a retry resend it
        if logger is not None:
            logger.warning('Could not record a pushed message', exc_info=True)


async def _require_delivery(
    service: InteractionServiceContract,
    interaction: Interaction,
    sent: bool,
    config: HuginnConfig | None,
) -> None:
    if sent and interaction.status != 'cancelled':
        return
    await service.cancel_one(interaction.id)
    if config is not None and (
        CHANNELS.key not in config.sections
        or interaction.channel not in config.section(CHANNELS).root
    ):
        raise ChannelError(f'channel {interaction.channel!r} is not configured')
    raise MessageNotSentError('interaction was not delivered')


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
        config: HuginnConfig | None = None,
        *,
        transcripts: Callable[[], TranscriptServiceContract | None] = lambda: None,
        logger: Logger | None = None,
    ) -> None:
        self.transcripts = transcripts
        self.logger = logger
        self.config = config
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
        decisions = tuple(
            action for action in body.actions if action.kind == 'decision'
        )
        spec = None
        if decisions:
            try:
                spec = InteractionSpec(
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
                    chat_turn=True,
                )
            except ValidationError as error:
                raise RequestValidationError(
                    [
                        {**item, 'loc': ('body', 'actions', *item['loc'])}
                        for item in error.errors(
                            include_url=False,
                            include_input=False,
                            include_context=False,
                        )
                    ],
                ) from error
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
        interaction_id = None
        try:
            if spec is not None and self.interactions is not None:
                interaction, sent = await self.interactions.create(
                    channel,
                    chat,
                    spec,
                    delivery=options,
                )
                await _require_delivery(
                    self.interactions,
                    interaction,
                    sent,
                    self.config,
                )
                if interaction.anchor_id is None:
                    raise RuntimeError('interaction was created without an anchor')
                interaction_id = interaction.id
                receipt = PushedMessage(
                    anchor_id=interaction.anchor_id,
                    channel=channel,
                    chat=chat,
                    external_message_id=interaction.external_message_id or '',
                )
            else:
                sent = await self.notifier.notify(
                    channel,
                    chat,
                    body.text,
                    options=options,
                )
                external_id = (
                    sent.external_id
                    if sent is not None
                    else f'push:{self.guid.generate()}'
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
            await remember_push(
                self.transcripts,
                self.logger,
                channel,
                chat,
                client.key,
                body.agent,
                body.text,
                body.context,
                sensitive=body.sensitive,
            )
            await self.store.own(
                client.key,
                receipt,
                body.model_dump(mode='json'),
                interaction_id,
            )
            if key is not None:
                await self.store.finish(client.key, key, receipt)
            return receipt, False
        except (
            ChannelError,
            MessageNotSentError,
            ValidationError,
            RequestValidationError,
        ):
            if key is not None:
                await asyncio.shield(self.store.forget(client.key, key))
            raise
