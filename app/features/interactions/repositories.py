from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    Text,
    column,
    exists,
    func,
    or_,
    select,
    table,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import Update

from app.features.conversations.contracts import InteractionAnchorServiceContract
from lib.database import GUID
from lib.guid import GUIDContract

from .approvals import payload_digest
from .entities import ActionProposal, Interaction, InteractionResponse, InteractionSpec
from .exceptions import InteractionNotFoundError, InteractionRefusedError
from .sources.sqlalchemy import InteractionRecord

CHANNEL = 'huginn_interactions'

_ANCHORS = table(
    'conversation_anchor',
    column('interaction_id', GUID()),
    column('agent', Text()),
    schema='public',
)


class InteractionRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        anchors: InteractionAnchorServiceContract,
    ) -> None:
        self.anchors = anchors
        self.session = session
        self.guid = guid

    async def create(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec | ActionProposal,
        now: datetime,
        expires_at: datetime,
    ) -> tuple[Interaction, tuple[Interaction, ...]]:
        conversation = await self.anchors.prepare(self.session, channel, chat)
        options = dict[str, JsonValue](
            choices=[choice.model_dump() for choice in spec.choices],
            free_text=spec.free_text,
            links=[link.model_dump() for link in spec.links],
            chat_turn=spec.chat_turn,
        )
        if (
            spec.account is not None
            and spec.agent_run_id is not None
            and spec.worker_attempt is not None
        ):
            if (
                await self.worker_input(spec.agent_run_id, spec.worker_attempt)
                is not None
            ):
                raise InteractionRefusedError(
                    'This run attempt already has a blocking interaction.',
                )
            options['worker_attempt'] = spec.worker_attempt
        cancelled = tuple[Interaction, ...]()
        if spec.kind == 'ask_user' and spec.agent is not None:
            previous = tuple(
                item.id
                for item in await self._pending(conversation)
                if item.kind == 'ask_user' and item.agent == spec.agent
            )
            if previous:
                cancelled = await self._change(
                    update(InteractionRecord)
                    .where(
                        InteractionRecord.conversation_id == conversation,
                        InteractionRecord.id.in_(previous),
                        InteractionRecord.status == 'pending',
                    )
                    .values(status='cancelled', updated_at=now)
                    .returning(InteractionRecord.id),
                )
        payload = spec.payload if isinstance(spec, ActionProposal) else None
        record = InteractionRecord(
            action_payload=payload,
            payload_digest=payload_digest(payload) if payload is not None else None,
            id=self.guid.generate(),
            conversation_id=conversation,
            account_id=spec.account,
            agent_run_id=spec.agent_run_id,
            kind=spec.kind,
            status='pending',
            prompt=spec.prompt,
            options=options,
            expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        self.session.add(record)
        await self.session.flush()
        await self.anchors.attach(
            self.session,
            conversation,
            record.id,
            spec.agent,
            spec.context,
        )
        return await self.get(record.id), cancelled

    async def worker_input(self, run: UUID, attempt: int) -> Interaction | None:
        options = type_coerce(InteractionRecord.options, JSONB)
        identifier = await self.session.scalar(
            select(InteractionRecord.id)
            .where(
                InteractionRecord.agent_run_id == run,
                options['worker_attempt'].as_integer() == attempt,
            )
            .with_for_update(),
        )
        return None if identifier is None else await self.get(identifier)

    async def get(self, identifier: UUID, *, for_update: bool = False) -> Interaction:
        record = await self.session.get(
            InteractionRecord,
            identifier,
            populate_existing=True,
            with_for_update=for_update,
        )
        if record is None:
            raise InteractionNotFoundError('interaction not found')
        anchors = await self.anchors.find(self.session, identifier=identifier)
        if not anchors:
            raise InteractionNotFoundError('interaction anchor not found')
        anchor = anchors[0]
        options = record.options if isinstance(record.options, dict) else {}
        return Interaction.model_validate(
            {
                'id': record.id,
                'status': record.status,
                'kind': record.kind,
                'channel': anchor.channel,
                'chat': anchor.chat,
                'prompt': record.prompt,
                'choices': options.get('choices', []),
                'free_text': options.get('free_text', False),
                'links': options.get('links', []),
                'chat_turn': options.get('chat_turn', False),
                'account_id': record.account_id,
                'agent_run_id': record.agent_run_id,
                'agent': anchor.agent if anchor else None,
                'anchor_id': anchor.id if anchor else None,
                'external_message_id': anchor.external_message_id if anchor else None,
                'response': record.response,
                'resolved_by_account_id': record.resolved_by_account_id,
                'expires_at': record.expires_at,
                'resolved_at': record.resolved_at,
                'consumed_at': record.consumed_at,
            },
        )

    async def amend_prompt(
        self,
        identifier: UUID,
        text: str,
        now: datetime,
    ) -> Interaction:
        await self.session.execute(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status == 'pending',
                InteractionRecord.expires_at > now,
            )
            .values(prompt=text, updated_at=now),
        )
        return await self.get(identifier)

    async def delivered(self, identifier: UUID, external_id: str) -> Interaction:
        await self.anchors.delivered(self.session, identifier, external_id)
        return await self.get(identifier)

    async def resolve(
        self,
        identifier: UUID,
        account: UUID,
        response: InteractionResponse,
        now: datetime,
    ) -> Interaction:
        resolved = await self.session.scalar(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status == 'pending',
                InteractionRecord.expires_at > now,
                or_(
                    (InteractionRecord.kind != 'propose_action')
                    & InteractionRecord.account_id.is_(None),
                    InteractionRecord.account_id == account,
                ),
            )
            .values(
                status='resolved',
                response=response.model_dump(mode='json'),
                resolved_by_account_id=account,
                resolved_at=now,
                updated_at=now,
            )
            .returning(InteractionRecord.id),
        )
        if resolved is None:
            interaction = await self.get(identifier)
            if interaction.account_id is not None and interaction.account_id != account:
                raise InteractionRefusedError('not yours')
            reason = interaction.status
            if reason == 'pending' and interaction.expires_at <= now:
                reason = 'expired'
            if reason in {'resolved', 'consumed'}:
                reason = 'already answered'
            raise InteractionRefusedError(reason)
        await self.changed()
        return await self.get(identifier)

    async def consume(self, identifier: UUID, now: datetime) -> Interaction:
        claimed = await self.session.scalar(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status == 'resolved',
                InteractionRecord.kind != 'propose_action',
            )
            .values(status='consumed', consumed_at=now, updated_at=now)
            .returning(InteractionRecord.id),
        )
        if claimed is None:
            raise InteractionRefusedError('already consumed')
        await self.changed()
        return await self.get(identifier)

    async def restore(self, interaction: Interaction, now: datetime) -> None:
        restored = await self.session.scalar(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == interaction.id,
                InteractionRecord.status == 'consumed',
                InteractionRecord.consumed_at == interaction.consumed_at,
            )
            .values(status='resolved', consumed_at=None, updated_at=now)
            .returning(InteractionRecord.id),
        )
        if restored is not None:
            await self.changed()

    async def retryable(
        self,
        after: datetime,
        before: datetime,
    ) -> tuple[Interaction, ...]:
        ids = await self.session.scalars(
            select(InteractionRecord.id)
            .where(
                InteractionRecord.status == 'resolved',
                InteractionRecord.kind != 'propose_action',
                InteractionRecord.resolved_at >= after,
                InteractionRecord.resolved_at < before,
                exists(
                    select(_ANCHORS.c.interaction_id).where(
                        _ANCHORS.c.interaction_id == InteractionRecord.id,
                        _ANCHORS.c.agent.is_not(None),
                    ),
                ),
            )
            .order_by(InteractionRecord.resolved_at, InteractionRecord.id),
        )
        return tuple([await self.get(identifier) for identifier in ids])

    async def pending(self, channel: str, chat: str) -> tuple[Interaction, ...]:
        conversation = await self.anchors.conversation_id(self.session, channel, chat)
        return () if conversation is None else await self._pending(conversation)

    async def _pending(self, conversation: UUID) -> tuple[Interaction, ...]:
        ids = await self.session.scalars(
            select(InteractionRecord.id)
            .where(
                InteractionRecord.conversation_id == conversation,
                InteractionRecord.status == 'pending',
            )
            .order_by(InteractionRecord.created_at.desc(), InteractionRecord.id.desc()),
        )
        return tuple([await self.get(identifier) for identifier in ids])

    async def cancel(
        self,
        channel: str,
        chat: str,
        now: datetime,
    ) -> tuple[Interaction, ...]:
        conversation = await self.anchors.conversation_id(self.session, channel, chat)
        if conversation is None:
            return ()
        return await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.conversation_id == conversation,
                InteractionRecord.status == 'pending',
            )
            .values(status='cancelled', updated_at=now)
            .returning(InteractionRecord.id),
        )

    async def cancel_one(
        self,
        identifier: UUID,
        now: datetime,
        *,
        delivery_failed: bool = False,
    ) -> None:
        statement = (
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status == 'pending',
            )
            .values(status='cancelled', updated_at=now)
            .returning(InteractionRecord.id)
        )
        if delivery_failed:
            statement = statement.values(
                options=type_coerce(InteractionRecord.options, JSONB).delete_path(
                    ['worker_attempt'],
                ),
            )
        changed = await self.session.scalar(statement)
        if changed is not None:
            await self.changed()

    async def expire(self, now: datetime) -> tuple[Interaction, ...]:
        return await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.status == 'pending',
                InteractionRecord.expires_at <= now,
            )
            .values(status='expired', updated_at=now)
            .returning(InteractionRecord.id),
        )

    async def _change(self, statement: Update) -> tuple[Interaction, ...]:
        identifiers = list(await self.session.scalars(statement))
        if identifiers:
            await self.changed()
        return tuple([await self.get(identifier) for identifier in identifiers])

    async def changed(self) -> None:
        await self.session.execute(select(func.pg_notify(CHANNEL, 'changed')))
