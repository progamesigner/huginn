import asyncio
import hashlib
import json
from operator import not_
from typing import Annotated
from uuid import UUID

from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.channels import ActionButton, ChannelError, MessageNotSentError
from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.core.exceptions import InvalidRequestError
from app.core.targets import TargetScope
from app.features.channels.config import CHANNELS
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import (
    Interaction,
    InteractionContent,
    InteractionSpec,
    ResponseInput,
)
from app.features.interactions.exceptions import InteractionNotFoundError
from app.features.messages.identity import asserted
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import PushedMessage, PushMessageRequest
from lib.router import RequestValidationError

from .delivery import _require_delivery
from .exceptions import ForbiddenAgentError, IdempotencyMismatchError


class CreateInteraction(InteractionContent):
    channel: str | None = None
    chat: str | None = None
    account: Annotated[str | None, Field(min_length=1)] = None
    # NOTE: left out when empty, so idempotency keys from before this field still match
    thread_key: Annotated[str, Field(max_length=256, exclude_if=not_)] = ''


class InteractionHTTP:
    def __init__(
        self,
        service: InteractionServiceContract,
        identities: IdentityResolutionServiceContract,
        store: PushStore,
        config: HuginnConfig | None = None,
    ) -> None:
        self.config = config
        self.service = service
        self.identities = identities
        self.store = store

    @staticmethod
    def public(interaction: Interaction) -> Interaction:
        if (interaction.external_message_id or '').startswith('interaction:'):
            return interaction.model_copy(update={'external_message_id': None})
        return interaction

    def scope(self, client: ApiClient) -> TargetScope:
        channels = (
            frozenset(self.config.section(CHANNELS).root)
            if self.config is not None and CHANNELS.key in self.config.sections
            else frozenset()
        )
        return TargetScope(client, channels)

    def target(
        self,
        client: ApiClient,
        channel: str | None,
        chat: str | None,
        agent: str | None,
    ) -> tuple[str, str]:
        if agent is not None and agent not in client.agents:
            raise ForbiddenAgentError('API key may not target this agent')
        target = self.scope(client).target(channel, chat)
        if target.chat is None:
            raise InvalidRequestError('Target chat is required')
        return target.channel, target.chat

    async def create(
        self,
        body: CreateInteraction,
        client: ApiClient,
        key: str | None,
    ) -> tuple[Interaction, bool]:
        channel, chat = self.target(client, body.channel, body.chat, body.agent)
        account = None
        if body.account is not None:
            user = await self.identities.find_by_handle(body.account)
            if user is None:
                raise InvalidRequestError('unknown account handle')
            account = user.id
        spec = InteractionSpec.model_validate(
            {
                **body.model_dump(exclude={'channel', 'chat', 'account', 'thread_key'}),
                'account': account,
                'api_key': client.key,
                'denied_tools': tuple(sorted(client.denied_tools)),
                'idempotency_key': f'interactions:{key}' if key is not None else None,
            },
        )
        namespace = f'interactions:{client.key}'
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    'request': body.model_dump(mode='json'),
                    'channel': channel,
                    'chat': chat,
                    'account': str(account) if account else None,
                },
                sort_keys=True,
                separators=(',', ':'),
            ).encode(),
        ).hexdigest()
        spec = spec.model_copy(
            update={
                'request_fingerprint': fingerprint,
                'request': PushMessageRequest(
                    text=body.prompt,
                    urgency=body.urgency,
                    channel=channel,
                    chat=chat,
                    agent=body.agent,
                    context=body.context,
                    actions=tuple(
                        ActionButton(
                            label=choice.label,
                            kind='decision',
                            value=choice.value,
                        )
                        for choice in body.choices
                    )
                    + body.links,
                ).model_dump(mode='json')
                | {'expires_in_s': body.expires_in_s},
            },
        )
        replayed = False

        async def accept(session: AsyncSession) -> Interaction | None:
            nonlocal replayed
            if key is None:
                return None
            receipt = await self.store.reserve(
                namespace,
                key,
                fingerprint,
                session=session,
            )
            if receipt is None:
                return None
            replayed = True
            return await self.service.by_anchor(receipt.anchor_id)

        try:
            interaction, sent = await self.service.create(
                channel,
                chat,
                spec,
                acceptance=accept,
                thread_key=body.thread_key,
            )
            if replayed:
                return self.public(interaction), True
            await _require_delivery(self.service, interaction, sent, self.config)
            if interaction.anchor_id is None:
                raise RuntimeError('interaction was created without an anchor')
            receipt = PushedMessage(
                anchor_id=interaction.anchor_id,
                channel=channel,
                chat=chat,
                external_message_id=None
                if self.service.durable is True
                else interaction.external_message_id,
                delivery_event_id=interaction.anchor_id
                if self.service.durable is True
                else None,
                delivery_status='pending' if self.service.durable is True else 'sent',
            )
            if key is not None:
                await self.store.finish(
                    namespace,
                    key,
                    receipt,
                )
            return self.public(interaction), False
        except (
            ChannelError,
            MessageNotSentError,
            ValidationError,
            RequestValidationError,
        ):
            if key is not None:
                await asyncio.shield(self.store.forget(namespace, key))
            raise
        except ValueError as error:
            if str(error) == 'Idempotency conflict':
                raise IdempotencyMismatchError(
                    'idempotency key was used for different content',
                ) from error
            raise

    async def get(
        self,
        identifier: UUID,
        client: ApiClient,
        wait: float = 0,
    ) -> Interaction:
        interaction = await self.service.get(identifier)
        self.scope(client).resource(
            interaction.channel,
            interaction.chat,
            interaction.agent,
            not_found=InteractionNotFoundError,
        )
        return self.public(
            await self.service.get(identifier, wait) if wait else interaction,
        )

    async def respond(
        self,
        identifier: UUID,
        body: ResponseInput,
        client: ApiClient,
    ) -> Interaction:
        interaction = await self.get(identifier, client)
        principal = await self.identities.resolve('http', client.key, asserted(client))
        account = principal.user_id if isinstance(principal, LinkedPrincipal) else None
        resolved, replayed = await self.service.resolve_once(
            identifier,
            account,
            body,
            channel=interaction.channel,
            chat=interaction.chat,
        )
        if replayed:
            return self.public(resolved)
        origin = None
        if isinstance(principal, LinkedPrincipal) and interaction.agent is not None:
            origin = RunOrigin(
                agent=interaction.agent,
                actor=principal.stable_key,
                channel=interaction.channel,
                chat=interaction.chat,
                account=str(principal.user_id),
                handle=principal.handle,
                display_name=principal.display_name,
                memory_scope=principal.memory_scope,
                bindings=principal.bindings,
            )
        return self.public(await self.service.continue_turn(resolved, origin))
