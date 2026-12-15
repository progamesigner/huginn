import asyncio
import hashlib
import json
from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from pydantic import Field, ValidationError

from app.contracts.auth import ApiClient
from app.contracts.channels import ActionButton, ChannelError, MessageNotSentError
from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.core.exceptions import InvalidRequestError
from app.features.agents.contracts import TranscriptServiceContract
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import (
    Interaction,
    InteractionContent,
    InteractionSpec,
    ResponseInput,
)
from app.features.messages.identity import asserted
from app.features.messages.push import _require_delivery, _target, remember_push
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import PushedMessage, PushMessageRequest
from lib.observability import Logger
from lib.router import RequestValidationError


class CreateInteraction(InteractionContent):
    channel: str | None = None
    chat: str | None = None
    account: Annotated[str | None, Field(min_length=1)] = None


class InteractionHTTP:
    def __init__(
        self,
        service: InteractionServiceContract,
        identities: IdentityResolutionServiceContract,
        store: PushStore,
        config: HuginnConfig | None = None,
        *,
        transcripts: Callable[[], TranscriptServiceContract | None] = lambda: None,
        logger: Logger | None = None,
    ) -> None:
        self.transcripts = transcripts
        self.logger = logger
        self.config = config
        self.service = service
        self.identities = identities
        self.store = store

    @staticmethod
    def target(
        client: ApiClient,
        channel: str | None,
        chat: str | None,
        agent: str | None,
    ) -> tuple[str, str]:
        return _target(
            PushMessageRequest(
                text='interaction',
                channel=channel,
                chat=chat,
                agent=agent,
            ),
            client,
        )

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
                **body.model_dump(exclude={'channel', 'chat', 'account'}),
                'account': account,
            },
        )
        namespace = f'interactions:{client.key}'
        if key is not None:
            fingerprint = hashlib.sha256(
                json.dumps(
                    body.model_dump(mode='json'),
                    sort_keys=True,
                    separators=(',', ':'),
                ).encode(),
            ).hexdigest()
            receipt = await self.store.reserve(namespace, key, fingerprint)
            if receipt is not None:
                return await self.service.by_anchor(receipt.anchor_id), True
        try:
            interaction, sent = await self.service.create(channel, chat, spec)
            await _require_delivery(self.service, interaction, sent, self.config)
            if interaction.anchor_id is None:
                raise RuntimeError('interaction was created without an anchor')
            receipt = PushedMessage(
                anchor_id=interaction.anchor_id,
                channel=channel,
                chat=chat,
                external_message_id=interaction.external_message_id or '',
            )
            await remember_push(
                self.transcripts,
                self.logger,
                channel,
                chat,
                client.key,
                body.agent,
                body.prompt,
                body.context,
            )
            await self.store.own(
                client.key,
                receipt,
                PushMessageRequest(
                    text=body.prompt,
                    urgency=body.urgency,
                    channel=channel,
                    chat=chat,
                    agent=body.agent,
                    actions=tuple(
                        ActionButton(
                            label=choice.label,
                            kind='decision',
                            value=choice.value,
                        )
                        for choice in body.choices
                    )
                    + body.links,
                    context=body.context,
                ).model_dump(mode='json')
                | {'expires_in_s': body.expires_in_s},
                interaction.id,
            )
            if key is not None:
                await self.store.finish(
                    namespace,
                    key,
                    PushedMessage(
                        anchor_id=interaction.anchor_id,
                        channel=channel,
                        chat=chat,
                        external_message_id=interaction.external_message_id or '',
                    ),
                )
            return interaction, False
        except (
            ChannelError,
            MessageNotSentError,
            ValidationError,
            RequestValidationError,
        ):
            if key is not None:
                await asyncio.shield(self.store.forget(namespace, key))
            raise

    async def get(
        self,
        identifier: UUID,
        client: ApiClient,
        wait: float = 0,
    ) -> Interaction:
        interaction = await self.service.get(identifier)
        self.target(client, interaction.channel, interaction.chat, interaction.agent)
        return await self.service.get(identifier, wait) if wait else interaction

    async def respond(
        self,
        identifier: UUID,
        body: ResponseInput,
        client: ApiClient,
    ) -> Interaction:
        interaction = await self.get(identifier, client)
        principal = await self.identities.resolve('http', client.key, asserted(client))
        account = principal.user_id if isinstance(principal, LinkedPrincipal) else None
        resolved = await self.service.resolve(
            identifier,
            account,
            body,
            channel=interaction.channel,
            chat=interaction.chat,
        )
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
        return await self.service.continue_turn(resolved, origin)
