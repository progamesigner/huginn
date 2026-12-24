from collections.abc import Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    column,
    exists,
    false,
    func,
    or_,
    select,
    table,
    type_coerce,
    update,
)
from sqlalchemy import (
    cast as cast_sql,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql.dml import Update

from app.contracts.channels import DECISION_DONE, ActionButton, MessageOptions
from app.contracts.notices import Notice
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import (
    DeliveryRepository,
    EventConversationRecord,
    EventDraft,
    EventRepository,
    bind_conversation,
    check_claim,
    lock_chats,
)
from app.features.notices.providers import notice_body
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract

from .approvals import payload_digest, spent
from .entities import (
    ActionProposal,
    Interaction,
    InteractionResponse,
    InteractionSpec,
    TaskReview,
)
from .exceptions import (
    RUN_ENDED,
    InteractionNotFoundError,
    InteractionRefusedError,
)
from .sources.sqlalchemy import InteractionRecord

CHANNEL = 'huginn_interactions'

_EVENT = table(
    'conversation_event',
    column('id', GUID()),
    column('kind', Text()),
    column('body', JSONB()),
    column('interaction_id', GUID()),
    schema='public',
)
_MAPPING = table(
    'conversation_event_message',
    column('delivery', JSONB()),
    schema='public',
)

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('conversation_id', GUID()),
    column('interaction_id', GUID()),
    column('task_id', GUID()),
    column('runtime_kind', Text()),
    column('status', Text()),
    column('created_at', Timestamp()),
    schema='public',
)
# NOTE: a card that lets one call of a tool run, unlike the choices an agent offers
_TOOL_CALL = func.coalesce(
    type_coerce(InteractionRecord.options, JSONB)['tool_call'].as_boolean(),
    false(),
)

_LAST_RUN_FAILED = (InteractionRecord.status == 'consumed') & (
    select(_RUN.c.status)
    .where(_RUN.c.interaction_id == InteractionRecord.id)
    .order_by(_RUN.c.created_at.desc(), _RUN.c.id.desc())
    .limit(1)
    .scalar_subquery()
    .in_(('failed',))
)


def _in_thread(
    thread_key: str | ColumnElement[str] | InstrumentedAttribute[str],
) -> ColumnElement[bool]:
    # NOTE: a card from before conversations were recorded belongs to the chat itself
    return (
        func.coalesce(
            select(EventConversationRecord.thread_key)
            .where(EventConversationRecord.id == InteractionRecord.conversation_id)
            # NOTE: inside an exists(), it would otherwise read every interaction
            .correlate(InteractionRecord)
            .scalar_subquery(),
            '',
        )
        == thread_key
    )


type _Spec = InteractionSpec | ActionProposal | TaskReview


def _card_body(spec: _Spec) -> dict[str, JsonValue]:
    return (
        {'request': spec.request}
        if isinstance(spec, InteractionSpec) and spec.request is not None
        else {'notice': notice_body(spec.notice)}
        if isinstance(spec, TaskReview)
        else {}
    ) | {
        'request_fingerprint': spec.request_fingerprint
        if isinstance(spec, InteractionSpec)
        else None,
        'kind': spec.kind,
        'text': spec.prompt,
        'context': spec.context,
        'sensitive': spec.sensitive if isinstance(spec, InteractionSpec) else False,
        'choices': [choice.model_dump(mode='json') for choice in spec.choices],
        'free_text': spec.free_text,
        'expires_in_s': spec.expires_in_s,
        'urgency': spec.urgency,
        'links': [link.model_dump(mode='json') for link in spec.links],
    }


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
        spec: _Spec,
        now: datetime,
        expires_at: datetime,
        *,
        delivery: MessageOptions | None = None,
        target: UUID | None = None,
        author: EventDraft | None = None,
        conversation_id: UUID | None = None,
        thread_key: str = '',
    ) -> tuple[Interaction, tuple[Interaction, ...]]:
        if (
            isinstance(spec, InteractionSpec)
            and spec.api_key is not None
            and spec.idempotency_key is not None
        ):
            existing = await EventRepository(self.session, self.guid, now).keyed(
                spec.api_key,
                spec.idempotency_key,
            )
            if existing is not None:
                if existing.interaction_id is None or any(
                    cast(dict[str, JsonValue], existing.body).get(key) != value
                    for key, value in _card_body(spec).items()
                ):
                    raise ValueError('Idempotency conflict')
                previous = await self.get(existing.interaction_id)
                if (
                    previous.channel,
                    previous.chat,
                    previous.agent,
                    previous.account_id,
                    previous.agent_run_id,
                    previous.chat_turn,
                ) != (
                    channel,
                    chat,
                    spec.agent,
                    spec.account,
                    spec.agent_run_id,
                    spec.chat_turn,
                ):
                    raise ValueError('Idempotency conflict')
                if previous.chat_id is None or previous.conversation_id is None:
                    raise ValueError('Card has no conversation binding')
                await bind_conversation(
                    self.session,
                    self.guid,
                    previous.chat_id,
                    now,
                    conversation_id=previous.conversation_id,
                )
                if previous.status == 'cancelled' and (
                    previous.external_message_id or ''
                ).startswith('interaction:'):
                    await self.session.execute(
                        update(InteractionRecord)
                        .where(InteractionRecord.id == previous.id)
                        .values(
                            status='pending',
                            expires_at=expires_at,
                            updated_at=now,
                        ),
                    )
                return await self.get(previous.id), ()
        conversation = await self.anchors.prepare(self.session, channel, chat)
        binding = await bind_conversation(
            self.session,
            self.guid,
            conversation,
            now,
            parent_run_id=spec.agent_run_id,
            conversation_id=conversation_id,
            thread_key=thread_key,
        )
        await check_claim(
            self.session,
            spec.agent_run_id,
            spec.agent_run_claim,
            'work',
        )
        options = dict[str, JsonValue](
            choices=[choice.model_dump() for choice in spec.choices],
            free_text=spec.free_text,
            links=[link.model_dump() for link in spec.links],
            chat_turn=spec.chat_turn,
        )
        if spec.denied_tools:
            options['denied_tools'] = list(spec.denied_tools)
        if spec.participants:
            options['participants'] = list(spec.participants)
        if isinstance(spec, ActionProposal) and spec.tool_call:
            options['tool_call'] = True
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
                for item in await self._pending(conversation, binding.thread_key)
                if item.kind == 'ask_user' and item.agent == spec.agent
            )
            if previous:
                cancelled = await self._change(
                    update(InteractionRecord)
                    .where(
                        InteractionRecord.chat_id == conversation,
                        InteractionRecord.id.in_(previous),
                        InteractionRecord.status == 'pending',
                    )
                    .values(status='cancelled', updated_at=now)
                    .returning(InteractionRecord.id),
                    now=now,
                )
        payload = spec.payload if isinstance(spec, ActionProposal) else None
        record = InteractionRecord(
            action_payload=payload,
            payload_digest=payload_digest(payload) if payload is not None else None,
            id=self.guid.generate(),
            chat_id=conversation,
            conversation_id=binding.id,
            account_id=spec.account,
            agent_run_id=spec.agent_run_id,
            # NOTE: a question asked while working on a task belongs to that task
            task_id=spec.task
            if isinstance(spec, TaskReview)
            else select(_RUN.c.task_id)
            .where(_RUN.c.id == spec.agent_run_id)
            .scalar_subquery(),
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
        api_key = spec.api_key if isinstance(spec, InteractionSpec) else None
        author_agent = spec.author_agent
        body = _card_body(spec)
        if (
            isinstance(spec, InteractionSpec)
            and api_key is not None
            and spec.request is not None
            and target is None
        ):
            body['owner'] = {
                'content': spec.request,
                'closed_label': None,
                'interaction_id': str(record.id),
                'interaction_ids': [str(record.id)],
                'deleted': False,
            }
        events = await EventRepository(self.session, self.guid, now).append(
            binding.id,
            [
                EventDraft(
                    kind='card',
                    author=author.author
                    if author is not None
                    else 'service'
                    if api_key
                    else 'agent'
                    if author_agent
                    else 'system',
                    api_key=author.api_key if author is not None else api_key,
                    agent=author.agent
                    if author is not None
                    else author_agent
                    if not api_key
                    else None,
                    account_id=author.account_id if author is not None else None,
                    actor_external_id=author.actor_external_id
                    if author is not None
                    else None,
                    actor_name=author.actor_name if author is not None else None,
                    interaction_id=record.id,
                    agent_run_id=spec.agent_run_id,
                    idempotency_key=spec.idempotency_key
                    if isinstance(spec, InteractionSpec)
                    else None,
                    body=body
                    | {
                        'expires_at': expires_at.isoformat(),
                        'delivery': {
                            'kind': 'interaction',
                            'agent': spec.agent,
                            'target': str(target) if target else None,
                            'enabled': target is None,
                            'options': (
                                delivery
                                or MessageOptions(
                                    urgency=spec.urgency,
                                    sensitive=getattr(spec, 'sensitive', False),
                                )
                            ).model_dump(mode='json'),
                        },
                    },
                ),
            ],
        )
        await self.anchors.attach(
            self.session,
            conversation,
            record.id,
            spec.agent,
            spec.context,
            event_id=events[0].id,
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
            .with_for_update(key_share=True),
        )
        return None if identifier is None else await self.get(identifier)

    async def get(self, identifier: UUID, *, for_update: bool = False) -> Interaction:
        if for_update:
            await self._lock_parent(identifier)
        record = await self.session.get(
            InteractionRecord,
            identifier,
            populate_existing=True,
            with_for_update={'key_share': True} if for_update else None,
        )
        if record is None:
            raise InteractionNotFoundError('interaction not found')
        anchors = await self.anchors.find(self.session, identifier=identifier)
        if not anchors:
            raise InteractionNotFoundError('interaction anchor not found')
        anchor = anchors[0]
        thread_key = (
            await self.session.scalar(
                select(EventConversationRecord.thread_key).where(
                    EventConversationRecord.id == record.conversation_id,
                ),
            )
            if record.conversation_id is not None
            else None
        )
        options = record.options if isinstance(record.options, dict) else {}
        return Interaction.model_validate(
            {
                'id': record.id,
                'chat_id': record.chat_id,
                'conversation_id': record.conversation_id,
                'thread_key': thread_key or '',
                'task_id': record.task_id,
                'status': record.status,
                'kind': record.kind,
                'channel': anchor.channel,
                'chat': anchor.chat,
                'prompt': record.prompt,
                'choices': options.get('choices', []),
                'free_text': options.get('free_text', False),
                'links': options.get('links', []),
                'chat_turn': options.get('chat_turn', False),
                'denied_tools': options.get('denied_tools', []),
                'participants': options.get('participants', []),
                'account_id': record.account_id,
                'agent_run_id': record.agent_run_id,
                'agent': anchor.agent if anchor else None,
                'anchor_id': anchor.id if anchor else None,
                'external_message_id': anchor.external_message_id if anchor else None,
                'delivery_status': anchor.delivery_status,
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
        interaction, replayed = await self.resolve_once(
            identifier,
            account,
            response,
            now,
        )
        if replayed:
            raise InteractionRefusedError('already answered', reason='already_answered')
        return interaction

    async def resolve_once(
        self,
        identifier: UUID,
        account: UUID,
        response: InteractionResponse,
        now: datetime,
    ) -> tuple[Interaction, bool]:
        await self._lock_parent(identifier)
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
                raise InteractionRefusedError('not yours', reason='not_yours')
            previous = interaction.response
            if (
                interaction.status in ('resolved', 'consumed')
                and interaction.resolved_by_account_id == account
                and previous is not None
                and (previous.index, previous.text) == (response.index, response.text)
            ):
                return interaction, True
            reason = interaction.status
            if reason == 'pending' and interaction.expires_at <= now:
                reason = 'expired'
            elif reason == 'cancelled' and await self._lets_a_tool_run(identifier):
                reason = RUN_ENDED
            if reason in {'resolved', 'consumed'}:
                reason = 'already answered'
            raise InteractionRefusedError(
                reason,
                reason={
                    'expired': 'expired',
                    RUN_ENDED: RUN_ENDED,
                    'already answered': 'already_answered',
                }.get(reason, 'refused'),
            )
        await self.changed()
        interaction = await self.get(identifier)
        label = (
            interaction.choices[response.index].label
            if response.index is not None
            else response.text or ''
        )
        await self._queue_actions(
            interaction,
            f'✓ {label}',
            now,
            label_code=('label.approve' if response.index == 0 else 'label.reject')
            if interaction.verdict and response.index is not None
            else None,
            chosen=True,
        )
        return interaction, False

    async def consume(self, identifier: UUID, now: datetime) -> Interaction:
        claimed = await self.session.scalar(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status == 'resolved',
                InteractionRecord.kind != 'propose_action',
                exists(
                    select(_EVENT.c.id).where(
                        _EVENT.c.kind == 'answer',
                        _EVENT.c.interaction_id == InteractionRecord.id,
                    ),
                ),
            )
            .values(status='consumed', consumed_at=now, updated_at=now)
            .returning(InteractionRecord.id),
        )
        if claimed is None:
            raise InteractionRefusedError(
                'answer has not started or is already consumed',
            )
        await self.changed()
        return await self.get(identifier)

    async def restore(self, interaction: Interaction, now: datetime) -> None:
        restored = await self.session.scalar(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == interaction.id,
                InteractionRecord.status == 'consumed',
                InteractionRecord.consumed_at == interaction.consumed_at,
                ~exists(
                    select(_EVENT.c.id).where(
                        _EVENT.c.kind == 'answer',
                        _EVENT.c.interaction_id == InteractionRecord.id,
                    ),
                ),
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
        now: datetime,
    ) -> tuple[Interaction, ...]:
        ids = await self.session.scalars(
            select(InteractionRecord.id)
            .where(*_continuable(after, now), InteractionRecord.resolved_at < before)
            .order_by(InteractionRecord.resolved_at, InteractionRecord.id),
        )
        return tuple([await self.get(identifier) for identifier in ids])

    async def retries(
        self,
        identifier: UUID,
        after: datetime,
        swept: datetime,
        now: datetime,
    ) -> bool:
        """Whether nobody has to ask again; an answer given up here never runs later."""
        try:
            card = await self.get(identifier, for_update=True)
        except InteractionNotFoundError:
            return False
        # NOTE: whoever cancelled the card has told the person
        if card.status == 'cancelled' and await self._lets_a_tool_run(identifier):
            return True
        if await self.session.scalar(
            select(InteractionRecord.id).where(
                InteractionRecord.id == identifier,
                # NOTE: an approval that expires before the sweep comes helps nobody
                *_continuable(after, swept),
            ),
        ):
            return True
        await self._expire_unspent(identifier, now)
        return False

    async def give_up(self, identifier: UUID, now: datetime) -> None:
        """Close an approval that nothing has spent, so that no sweep carries it out."""
        try:
            await self.get(identifier, for_update=True)
        except InteractionNotFoundError:
            return
        if await self._lets_a_tool_run(identifier):
            await self._expire_unspent(identifier, now)

    async def _expire_unspent(self, identifier: UUID, now: datetime) -> None:
        await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.id == identifier,
                InteractionRecord.status.in_(('resolved', 'consumed')),
                ~spent(InteractionRecord.id),
            )
            .values(status='expired', updated_at=now)
            .returning(InteractionRecord.id),
            now=now,
        )

    async def release(self, runs: Sequence[UUID], now: datetime) -> bool:
        """Close the tool cards of runs that ended badly, unless one is being carried out.

        True when an approval is: then the turn that carries it out owns the answer.
        """
        opened = (InteractionRecord.agent_run_id.in_(runs), _TOOL_CALL)
        cards = list(
            await self.session.scalars(
                select(InteractionRecord.id)
                .where(*opened)
                .order_by(InteractionRecord.id),
            ),
        )
        if not cards:
            return False
        for card in cards:
            await self._lock_parent(card)
        await self.session.execute(
            select(InteractionRecord.id)
            .where(InteractionRecord.id.in_(cards))
            .order_by(InteractionRecord.id)
            .with_for_update(key_share=True),
        )
        await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.id.in_(cards),
                InteractionRecord.status.in_(('pending', 'resolved')),
                ~spent(InteractionRecord.id),
            )
            .values(status='cancelled', updated_at=now)
            .returning(InteractionRecord.id),
            now=now,
        )
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        InteractionRecord.id.in_(cards),
                        or_(
                            InteractionRecord.status == 'consumed',
                            spent(InteractionRecord.id),
                        ),
                    ),
                ),
            ),
        )

    async def pending(
        self,
        channel: str,
        chat: str,
        thread_key: str = '',
    ) -> tuple[Interaction, ...]:
        conversation = await self.anchors.conversation_id(self.session, channel, chat)
        return (
            ()
            if conversation is None
            else await self._pending(conversation, thread_key)
        )

    async def _pending(
        self,
        conversation: UUID,
        thread_key: str,
    ) -> tuple[Interaction, ...]:
        ids = await self.session.scalars(
            select(InteractionRecord.id)
            .where(
                InteractionRecord.chat_id == conversation,
                InteractionRecord.status == 'pending',
                # NOTE: a review waits for its buttons, never for the next message
                InteractionRecord.kind != 'review',
                _in_thread(thread_key),
            )
            .order_by(InteractionRecord.created_at.desc(), InteractionRecord.id.desc()),
        )
        return tuple([await self.get(identifier) for identifier in ids])

    async def cancel(
        self,
        channel: str,
        chat: str,
        now: datetime,
        thread_key: str = '',
    ) -> tuple[Interaction, ...]:
        """Cancel what a conversation still asks; a task outlives it, with its card."""
        conversation = await self.anchors.conversation_id(self.session, channel, chat)
        if conversation is None:
            return ()
        await lock_chats(self.session, [conversation])
        pending = list(
            await self.session.scalars(
                select(InteractionRecord.id)
                .where(
                    InteractionRecord.chat_id == conversation,
                    InteractionRecord.status == 'pending',
                    InteractionRecord.kind != 'review',
                    _in_thread(thread_key),
                )
                .order_by(InteractionRecord.conversation_id, InteractionRecord.id),
            ),
        )
        for identifier in pending:
            await self._lock_parent(identifier)
        return await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.chat_id == conversation,
                InteractionRecord.status == 'pending',
                InteractionRecord.kind != 'review',
                _in_thread(thread_key),
            )
            .values(status='cancelled', updated_at=now)
            .returning(InteractionRecord.id),
            now=now,
        )

    async def cancel_one(
        self,
        identifier: UUID,
        now: datetime,
        *,
        delivery_failed: bool = False,
        queue_actions: bool = True,
    ) -> None:
        await self._lock_parent(identifier)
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
            if queue_actions:
                await self._queue_actions(
                    await self.get(identifier),
                    '',
                    now,
                    label_code='label.cancelled',
                )
            await self.changed()

    async def expire(self, now: datetime) -> tuple[Interaction, ...]:
        pending = list(
            await self.session.scalars(
                select(InteractionRecord)
                .where(
                    InteractionRecord.status == 'pending',
                    InteractionRecord.expires_at <= now,
                )
                .order_by(
                    InteractionRecord.chat_id,
                    InteractionRecord.conversation_id,
                    InteractionRecord.id,
                ),
            ),
        )
        await lock_chats(
            self.session,
            [item.chat_id for item in pending],
        )
        for item in pending:
            await self._lock_parent(item.id)
        return await self._change(
            update(InteractionRecord)
            .where(
                InteractionRecord.status == 'pending',
                InteractionRecord.expires_at <= now,
            )
            .values(status='expired', updated_at=now)
            .returning(InteractionRecord.id),
            now=now,
        )

    async def lapsed(self, before: datetime) -> tuple[UUID, ...]:
        """The answered cards that no turn could take up before their window closed."""
        ids = await self.session.scalars(
            select(InteractionRecord.id)
            .where(_lapsed(before))
            .order_by(InteractionRecord.resolved_at, InteractionRecord.id),
        )
        return tuple(ids.all())

    async def lapse(self, identifier: UUID, before: datetime, now: datetime) -> None:
        """Close such a card, and ask the person to resend what they approved."""
        # NOTE: locked before it is judged, as a turn of another chat may be spending it
        await self.get(identifier, for_update=True)
        for item in await self._change(
            update(InteractionRecord)
            .where(InteractionRecord.id == identifier, _lapsed(before))
            # NOTE: not expired, which tells the recovery that nobody has asked the person
            .values(status='cancelled', updated_at=now)
            .returning(InteractionRecord.id),
            now=now,
        ):
            # NOTE: whoever rejected the call has nothing to send again
            if item.response is not None and item.response.value == 'approve':
                await self._ask_again(item, now)

    async def _ask_again(self, interaction: Interaction, now: datetime) -> None:
        anchors = await self.anchors.find(self.session, identifier=interaction.id)
        if interaction.conversation_id is None or not anchors:
            return
        await EventRepository(self.session, self.guid, now).append(
            interaction.conversation_id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    # NOTE: an ended conversation takes only events of work it already has
                    interaction_id=interaction.id,
                    reply_to_id=anchors[0].event_id,
                    body={
                        **notice_body(Notice(code='callback.run_ended')),
                        'non_replay': True,
                        'delivery': {
                            'enabled': True,
                            'recipient': {
                                'account': str(interaction.resolved_by_account_id),
                            },
                        },
                    },
                ),
            ],
        )

    async def _change(
        self,
        statement: Update,
        *,
        now: datetime,
    ) -> tuple[Interaction, ...]:
        identifiers = list(await self.session.scalars(statement))
        if identifiers:
            await self.changed()
        items = tuple([await self.get(identifier) for identifier in identifiers])
        for item in items:
            if item.status in ('cancelled', 'expired'):
                await self._queue_actions(
                    item,
                    '',
                    now,
                    label_code='label.expired'
                    if item.status == 'expired'
                    else 'label.cancelled',
                )
        return items

    async def changed(self) -> None:
        await self.session.execute(select(func.pg_notify(CHANNEL, 'changed')))

    async def _lets_a_tool_run(self, identifier: UUID) -> bool:
        return bool(
            await self.session.scalar(
                select(_TOOL_CALL).where(InteractionRecord.id == identifier),
            ),
        )

    async def _lock_parent(self, identifier: UUID) -> None:
        record = await self.session.get(InteractionRecord, identifier)
        if record is not None and record.conversation_id is not None:
            await bind_conversation(
                self.session,
                self.guid,
                record.chat_id,
                record.created_at,
                conversation_id=record.conversation_id,
            )

    async def _queue_actions(
        self,
        interaction: Interaction,
        label: str,
        now: datetime,
        *,
        label_code: str | None = None,
        chosen: bool = False,
    ) -> None:
        anchors = await self.anchors.find(self.session, identifier=interaction.id)
        if not anchors or anchors[0].event_id is None:
            return
        mappings = DeliveryRepository(self.session, self.guid)
        owner = await mappings.controller(anchors[0].event_id)
        if owner is None or owner.interaction_id != interaction.id:
            return
        root = await mappings.root(owner.id)
        options = MessageOptions(
            actions=(
                ActionButton(label=label, kind='decision', value=DECISION_DONE),
                *interaction.links,
            ),
        )
        await EventRepository(self.session, self.guid, now).append(
            root.conversation_id,
            [
                EventDraft(
                    kind='revision',
                    author='system',
                    target_id=root.id,
                    body={
                        'actions_only': True,
                        'non_replay': True,
                        'delivery': {
                            'options': options.model_dump(mode='json'),
                            'action_labels': {
                                '0': {'code': label_code, 'chosen': chosen},
                            }
                            if label_code
                            else {},
                        },
                    },
                ),
            ],
        )


def _lapsed(before: datetime) -> ColumnElement[bool]:
    running = aliased(EventConversationRecord)
    return and_(
        _TOOL_CALL,
        InteractionRecord.resolved_at <= before,
        or_(InteractionRecord.status == 'resolved', _LAST_RUN_FAILED),
        ~spent(InteractionRecord.id),
        # NOTE: a turn may outlive the window, and the press may still wait behind it
        ~exists(
            select(_RUN.c.id)
            .join(running, running.id == _RUN.c.conversation_id)
            .where(
                _RUN.c.chat_id == InteractionRecord.chat_id,
                _in_thread(running.thread_key),
                _RUN.c.runtime_kind == 'api',
                _RUN.c.status == 'running',
            ),
        ),
    )


def _continuable(after: datetime, at: datetime) -> tuple[ColumnElement[bool], ...]:
    """The answers whose turn the sweep still runs, asked by it and by the recovery."""
    return (
        or_(
            InteractionRecord.status == 'resolved',
            _LAST_RUN_FAILED,
        ),
        or_(
            InteractionRecord.kind != 'propose_action',
            # NOTE: only one that nothing has spent, or its tool could run twice
            and_(
                _TOOL_CALL,
                InteractionRecord.expires_at > at,
                ~spent(InteractionRecord.id),
            ),
        ),
        InteractionRecord.resolved_at > after,
        or_(
            exists(
                select(_EVENT.c.interaction_id).where(
                    _EVENT.c.interaction_id == InteractionRecord.id,
                    _EVENT.c.kind == 'card',
                    _EVENT.c.body['delivery']['agent'].as_string().is_not(None),
                ),
            ),
            exists(
                select(_MAPPING.c.delivery).where(
                    _MAPPING.c.delivery['legacy'].as_boolean().is_(True),
                    _MAPPING.c.delivery['interaction_id'].as_string()
                    == cast_sql(InteractionRecord.id, Text()),
                    _MAPPING.c.delivery['agent'].as_string().is_not(None),
                ),
            ),
        ),
    )
