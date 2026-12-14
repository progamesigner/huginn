import asyncio
import hashlib
import json
import math
from typing import Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_object_session

from app.contracts.auth import ApiClient
from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    ChannelNotifierContract,
    MessageMutationTransientError,
    MessageMutationUnavailableError,
    MessageOptions,
)
from app.core.exceptions import InvalidRequestError
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, Interaction, InteractionSpec
from app.features.interactions.exceptions import InteractionRefusedError
from lib.observability import create_logger
from lib.router import RequestValidationError

from .exceptions import (
    ForbiddenAgentError,
    ForbiddenTargetError,
    MessageMutationBusyError,
    MessageNotFoundError,
)
from .push import _target
from .push_store import PushStore
from .schemas import (
    CancelInteractionRequest,
    EditMessageRequest,
    MutationResult,
    PushMessageRequest,
)
from .sources.sqlalchemy import OwnedMessageRecord

logger = create_logger(__name__)


class MessageLifecycle:
    def __init__(
        self,
        store: PushStore,
        notifier: ChannelNotifierContract,
        interactions: InteractionServiceContract,
    ) -> None:
        self.store = store
        self.notifier = notifier
        self.interactions = interactions

    @staticmethod
    def authorize(
        record: OwnedMessageRecord | None,
        client: ApiClient,
    ) -> OwnedMessageRecord:
        if record is None or record.api_key != client.key:
            raise MessageNotFoundError('message not found')
        body = PushMessageRequest.model_validate(record.content)
        try:
            _target(
                body.model_copy(
                    update={'channel': record.channel, 'chat': record.chat},
                ),
                client,
            )
        except ForbiddenAgentError, ForbiddenTargetError:
            raise MessageNotFoundError('message not found') from None
        return record

    async def mutate(
        self,
        identifier: UUID,
        client: ApiClient,
        operation: Literal['edit', 'delete', 'cancel'],
        body: EditMessageRequest | CancelInteractionRequest | None,
        key: str | None,
    ) -> MutationResult:
        namespace = f'lifecycle:{operation}:{identifier}:{client.key}'
        reserved = False
        try:
            async with self.store.owned(
                client.key,
                identifier,
                interaction=operation == 'cancel',
            ) as owned:
                record = self.authorize(owned, client)
                if key is not None:
                    fingerprint = hashlib.sha256(
                        json.dumps(
                            body.model_dump(mode='json') if body else {},
                            sort_keys=True,
                            separators=(',', ':'),
                        ).encode(),
                    ).hexdigest()
                    replay = await self.store.reserve_mutation(
                        namespace,
                        key,
                        fingerprint,
                    )
                    if replay is not None:
                        return replay
                    reserved = True
                if operation == 'cancel' and isinstance(body, CancelInteractionRequest):
                    result = await self.cancel(record, identifier, body)
                elif operation == 'edit' and isinstance(body, EditMessageRequest):
                    result = await self.edit(record, body)
                else:
                    result = await self.delete(record)
                if key is not None:
                    await self.store.finish(
                        namespace,
                        key,
                        result,
                        session=async_object_session(record),
                    )
            return result
        except BaseException as error:
            if reserved and key is not None:
                await asyncio.shield(self.store.forget(namespace, key))
            if isinstance(error, MessageMutationTransientError):
                raise MessageMutationBusyError(
                    str(error),
                    headers={'Retry-After': str(max(0, math.ceil(error.retry_after)))},
                ) from error
            if isinstance(error, ValidationError):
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
            raise

    async def cancel(
        self,
        record: OwnedMessageRecord,
        identifier: UUID,
        body: CancelInteractionRequest,
    ) -> MutationResult:
        interaction = await self.interactions.get(identifier)
        if interaction.status in {'resolved', 'consumed', 'expired'} or (
            interaction.status == 'pending'
            and interaction.expires_at <= self.store.clock.now()
        ):
            raise InteractionRefusedError(
                'interaction has already been answered or expired',
            )
        if interaction.status == 'cancelled' and record.closed_label is not None:
            return MutationResult(
                anchor_id=record.id,
                status='cancelled',
                interaction_id=identifier,
            )
        await self.interactions.cancel_one(identifier)
        interaction = await self.interactions.get(identifier)
        if interaction.status != 'cancelled':
            raise InteractionRefusedError(
                'interaction has already been answered or expired',
            )
        if identifier != record.interaction_id or record.deleted:
            return MutationResult(
                anchor_id=record.id,
                status='unchanged',
                interaction_id=identifier,
            )
        label = record.closed_label or body.label
        try:
            await self.notifier.set_actions(
                record.channel,
                record.chat,
                record.external_message_id,
                (
                    ActionButton(label=label, kind='decision', value=DECISION_DONE),
                    *interaction.links,
                ),
            )
        except MessageMutationUnavailableError as error:
            return MutationResult(
                anchor_id=record.id,
                status='unavailable',
                detail=str(error),
                interaction_id=identifier,
            )
        record.closed_label = label
        return MutationResult(
            anchor_id=record.id,
            status='cancelled',
            interaction_id=identifier,
        )

    async def current(self, record: OwnedMessageRecord) -> Interaction | None:
        if record.interaction_id is None:
            return None
        return await self.interactions.get(record.interaction_id)

    async def edit(
        self,
        record: OwnedMessageRecord,
        body: EditMessageRequest,
    ) -> MutationResult:
        if record.deleted:
            raise InvalidRequestError('message has been deleted')
        content = record.content if isinstance(record.content, dict) else {}
        expires_in_s = content.get('expires_in_s', 86400)
        if not isinstance(expires_in_s, int):
            expires_in_s = 86400
        original = PushMessageRequest.model_validate(content)
        updated = PushMessageRequest.model_validate(
            {
                **original.model_dump(),
                **body.model_dump(exclude_unset=True),
            },
        )
        if updated == original:
            return MutationResult(
                anchor_id=record.id,
                status='unchanged',
                interaction_id=record.interaction_id,
            )
        interaction = await self.current(record)
        options = MessageOptions(
            blocks=updated.blocks,
            actions=updated.actions,
            urgency=updated.urgency,
        )
        actions_changed = updated.actions != original.actions
        spec = None
        if actions_changed:
            decisions = tuple(
                action for action in updated.actions if action.kind == 'decision'
            )
            if decisions:
                spec = InteractionSpec(
                    kind=interaction.kind
                    if interaction and interaction.kind != 'propose_action'
                    else 'options',
                    prompt=updated.text,
                    expires_in_s=expires_in_s,
                    urgency=updated.urgency,
                    free_text=interaction.free_text if interaction else False,
                    account=interaction.account_id if interaction else None,
                    choices=tuple(
                        Choice(label=action.label, value=action.value)
                        for action in decisions
                    ),
                    links=tuple(
                        action for action in updated.actions if action.kind == 'link'
                    ),
                    agent=updated.agent,
                    context=updated.context,
                    chat_turn=interaction.chat_turn if interaction else True,
                )
        try:
            if actions_changed and (interaction is not None or spec is not None):
                replacement = await self.interactions.replace_message(
                    record.channel,
                    record.chat,
                    record.external_message_id,
                    record.interaction_id,
                    spec,
                    updated.text,
                    options,
                )
                record.interaction_id = replacement.id if replacement else None
                if replacement is not None:
                    record.interaction_ids = [*record.interaction_ids, replacement.id]
                record.closed_label = None
            elif interaction is not None:
                await self.interactions.edit_message(
                    interaction.id,
                    updated.text,
                    options,
                    record.closed_label,
                )
            else:
                await self.notifier.edit(
                    record.channel,
                    record.chat,
                    record.external_message_id,
                    updated.text,
                    options,
                )
        except MessageMutationUnavailableError as error:
            return MutationResult(
                anchor_id=record.id,
                status='unavailable',
                detail=str(error),
                interaction_id=record.interaction_id,
            )
        record.content = content | updated.model_dump(mode='json')
        return MutationResult(
            anchor_id=record.id,
            status='updated',
            interaction_id=record.interaction_id,
        )

    async def delete(self, record: OwnedMessageRecord) -> MutationResult:
        if record.deleted:
            return MutationResult(anchor_id=record.id, status='deleted')
        if record.interaction_id is not None:
            await self.interactions.cancel_one(record.interaction_id)
        try:
            await self.notifier.delete(
                record.channel,
                record.chat,
                record.external_message_id,
            )
        except MessageMutationUnavailableError as error:
            try:
                if record.interaction_id is not None:
                    interaction = await self.current(record)
                    if interaction is not None and interaction.status == 'cancelled':
                        await self.cancel(
                            record,
                            interaction.id,
                            CancelInteractionRequest(),
                        )
            except MessageMutationTransientError:
                raise
            except Exception:
                logger.warning(
                    'Could not close deleted card %s',
                    record.id,
                    exc_info=True,
                )
            return MutationResult(
                anchor_id=record.id,
                status='unavailable',
                detail=str(error),
            )
        record.deleted = True
        return MutationResult(anchor_id=record.id, status='deleted')
