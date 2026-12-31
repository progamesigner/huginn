import re
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import exists, func, or_, select, tuple_, update
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.contracts.channels import ArtifactKind, MessageOptions
from app.core.history import resolve_time_zone
from app.core.localization import localization_defaults, resolve_locale
from app.core.streaming import schedule_signal
from app.exts.telegram.delivery import plan_text, upload_fits
from app.features.conversations.delivery import (
    MAX_ATTEMPTS,
    Delivery,
    DeliveryError,
    DeliveryPlan,
    DeliveryReceipt,
    retry_delay,
)
from app.features.conversations.events import Event
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventBlobRecord,
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from app.features.identities.providers import (
    ExternalIdentityRecord,
    UserRecord,
)
from app.features.notices.providers import (
    artifact_failure_notice,
    notice_body,
    render_label,
    render_notice_body,
)
from lib.guid import GUIDContract
from lib.observability import create_logger

logger = create_logger(__name__)


def _has_interaction_button(markup: object) -> bool:
    if not isinstance(markup, dict):
        return False
    keyboard = markup.get('inline_keyboard')
    if not isinstance(keyboard, list):
        return False
    return any(
        isinstance(button, dict)
        and isinstance(button.get('callback_data'), str)
        and 'i:' in button['callback_data']
        for row in keyboard
        if isinstance(row, list)
        for button in row
    )


class DeliveryRepository:
    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def recipient(self, event: EventRecord) -> tuple[str, str]:
        default_locale, default_zone = localization_defaults(self.session.info)
        channel, chat = await self._destination(event.id)
        current = event
        account = None
        language = None
        external = None
        seen = set[UUID]()
        while current.id not in seen:
            seen.add(current.id)
            body = current.body if isinstance(current.body, dict) else {}
            delivery = body.get('delivery')
            recipient = (
                delivery.get('recipient') if isinstance(delivery, dict) else None
            )
            if isinstance(recipient, dict):
                account = account or recipient.get('account')
                language = language or recipient.get('language_code')
                external = external or recipient.get('external_user_id')
            if account is None and current.interaction_id is not None:
                account = await self.session.scalar(
                    sql_text(
                        'SELECT account_id FROM interaction WHERE id = :id',
                    ),
                    {'id': current.interaction_id},
                )
            if account is None and current.agent_run_id is not None:
                origin = await self.session.scalar(
                    sql_text(
                        'SELECT origin_scope FROM agent_run WHERE id = :id',
                    ),
                    {'id': current.agent_run_id},
                )
                if isinstance(origin, dict):
                    account = origin.get('account')
                    language = language or origin.get('language_code')
            if current.target_id is None:
                break
            parent = await self.session.get(EventRecord, current.target_id)
            if parent is None:
                break
            current = parent
        user = None
        if isinstance(account, (str, UUID)):
            try:
                user = await self.session.get(UserRecord, UUID(str(account)))
            except ValueError:
                pass
        if user is not None:
            if user.locale is None and language is None:
                link = await self.session.scalar(
                    select(ExternalIdentityRecord)
                    .where(
                        ExternalIdentityRecord.account_id == user.id,
                        ExternalIdentityRecord.provider == 'telegram',
                        ExternalIdentityRecord.realm == channel,
                    )
                    .order_by(ExternalIdentityRecord.id)
                    .limit(1),
                )
                if link is not None and isinstance(link.profile, dict):
                    language = link.profile.get('language_code')
        elif account is None:
            if external is None and chat.isdecimal() and int(chat) > 0:
                external = chat
            if isinstance(external, str):
                link = await self.session.scalar(
                    select(ExternalIdentityRecord).where(
                        ExternalIdentityRecord.provider == 'telegram',
                        ExternalIdentityRecord.realm == channel,
                        ExternalIdentityRecord.external_user_id == external,
                    ),
                )
                if link is not None:
                    user = await self.session.get(UserRecord, link.account_id)
                    if language is None and isinstance(link.profile, dict):
                        language = link.profile.get('language_code')
        return (
            resolve_locale(
                user.locale if user else None,
                language if isinstance(language, str) else None,
                default_locale,
            ),
            resolve_time_zone(user.time_zone if user else None, default_zone).key,
        )

    async def enqueue_event(self, event: EventRecord) -> tuple[Delivery, ...]:
        channel, chat = await self._destination(event.id)
        accepts = self.session.info.get('outbox_delivery')
        if not callable(accepts) or accepts(channel) is not True:
            return ()
        body = event.body if isinstance(event.body, dict) else {}
        metadata = body.get('delivery')
        metadata = metadata if isinstance(metadata, dict) else {}
        text = body.get('text')
        text = text if isinstance(text, str) else ''
        visible = (
            (
                event.kind == 'message'
                and (
                    event.author in ('agent', 'service')
                    or metadata.get('enabled') is True
                )
            )
            or event.kind in ('card', 'notice', 'revision', 'retraction')
            or (
                event.kind == 'reaction'
                and (event.author != 'user' or metadata.get('enabled') is True)
            )
        )
        visible = visible or (
            event.kind == 'run_result' and metadata.get('enabled') is True
        )
        if not visible or metadata.get('enabled') is False:
            return ()
        options = {
            key: deepcopy(body[key])
            for key in ('urgency', 'sensitive', 'blocks', 'actions')
            if key in body
        }
        configured_options = metadata.get('options')
        if isinstance(configured_options, dict):
            options.update(deepcopy(configured_options))
        if event.kind == 'card' and event.interaction_id is not None:
            choices = body.get('choices', [])
            links = body.get('links', [])
            options['actions'] = (
                [
                    {
                        'label': choice['label'],
                        'kind': 'decision',
                        'value': f'i:{event.interaction_id.hex}:{index}',
                    }
                    for index, choice in enumerate(
                        choices if isinstance(choices, list) else [],
                    )
                    if isinstance(choice, dict)
                ]
                + (links if isinstance(links, list) else [])
                + [
                    action
                    for action in cast(list[JsonValue], options.get('actions', []))
                    if isinstance(action, dict) and action.get('kind') == 'copy'
                ]
            )
        locale, zone = (
            await self.recipient(event)
            if event.kind == 'notice'
            or metadata.get('action_labels')
            or body.get('kind') in ('propose_action', 'review')
            else localization_defaults(self.session.info)
        )
        if event.kind == 'notice':
            text = render_notice_body(body, locale, zone)
            options.setdefault('urgency', 'silent')
        card_notice = body.get('notice')
        if isinstance(card_notice, dict):
            text = render_notice_body(card_notice, locale, zone)
        labels = metadata.get('action_labels')
        actions = options.get('actions')
        if isinstance(labels, dict) and isinstance(actions, list):
            for index, action in enumerate(actions):
                label = labels.get(str(index))
                if (
                    isinstance(action, dict)
                    and isinstance(label, dict)
                    and isinstance(label.get('code'), str)
                ):
                    action['label'] = render_label(
                        str(label['code']),
                        locale,
                        chosen=label.get('chosen') is True,
                    )
        if (
            event.kind == 'card'
            and body.get('kind') in ('propose_action', 'review')
            and isinstance(actions, list)
        ):
            for action, code in zip(
                actions,
                ('label.approve', 'label.reject'),
                strict=False,
            ):
                if isinstance(action, dict):
                    action['label'] = render_label(code, locale)
        parsed_options = MessageOptions.model_validate(options, strict=False)
        if event.kind in ('revision', 'retraction', 'reaction'):
            targets = (
                await self.message_parts(event.target_id) if event.target_id else ()
            )
            primary = [row for row in targets if 'duplicate_of' not in row.delivery]

            def targeted(
                operation: Literal[
                    'message',
                    'edit',
                    'delete',
                    'reaction',
                    'actions',
                    'artifact',
                ],
                row: Delivery,
                payload: dict[str, JsonValue] | None = None,
            ) -> DeliveryPlan:
                return DeliveryPlan(
                    operation=operation,
                    target_part=row.part,
                    payload=(payload or {}) | {'_target_event': str(row.event_id)},
                )

            if event.kind == 'retraction':
                plans = [targeted('delete', row) for row in targets]
            elif event.kind == 'reaction':
                plans = (
                    [
                        targeted(
                            'reaction',
                            primary[0],
                            {
                                'reaction': [{'type': 'emoji', 'emoji': body['emoji']}]
                                if body.get('emoji')
                                else [],
                            },
                        ),
                    ]
                    if primary
                    else []
                )
            elif body.get('actions_only') is True:
                payload = plan_text('actions', parsed_options)[0]['payload']
                plans = (
                    [
                        targeted(
                            'actions',
                            primary[-1],
                            {
                                'reply_markup': payload.get('reply_markup')
                                or {'inline_keyboard': []},
                            },
                        ),
                    ]
                    if primary
                    else []
                )
            else:
                pieces = plan_text(text, parsed_options)
                if primary and primary[0].delivery.get('legacy') is True:
                    pieces = pieces[:1]
                    primary = primary[:1]
                plans = [
                    targeted('edit', primary[index], piece['payload'])
                    if index < len(primary)
                    else DeliveryPlan(operation='message', payload=piece['payload'])
                    for index, piece in enumerate(pieces)
                ]
                plans.extend(targeted('delete', row) for row in primary[len(pieces) :])
        elif body.get('media_kind') in ('audio', 'document', 'image', 'video'):
            blob = await self.session.scalar(
                select(EventBlobRecord.blob_id).where(
                    EventBlobRecord.event_id == event.id,
                    EventBlobRecord.position == 0,
                ),
            )
            kind = body.get('media_kind')
            mime = body.get('mime')
            size = body.get('size')
            if (
                isinstance(kind, str)
                and isinstance(mime, str)
                and isinstance(size, int)
                and not upload_fits(cast(ArtifactKind, kind), mime, size)
            ):
                from app.features.conversations.events import EventDraft

                from .events import EventRepository

                name = body.get('name')
                failure = artifact_failure_notice(
                    name if isinstance(name, str) else None,
                    str(blob) if blob else None,
                    too_large=True,
                )
                await EventRepository(
                    self.session,
                    self.guid,
                    event.occurred_at,
                ).append(
                    event.conversation_id,
                    [
                        EventDraft(
                            kind='notice',
                            author='system',
                            target_id=event.id,
                            body={
                                **notice_body(failure),
                                'non_replay': True,
                            },
                        ),
                    ],
                )
                return ()
            plans = (
                [
                    DeliveryPlan(
                        operation='artifact',
                        payload={
                            'blob': str(blob),
                            'kind': body['media_kind'],
                            'mime': body.get('mime', 'application/octet-stream'),
                            'size': body.get('size', 0),
                            'name': body.get('name'),
                            'disable_notification': parsed_options.urgency == 'silent',
                            'protect_content': parsed_options.sensitive,
                        },
                    ),
                ]
                if blob is not None
                else []
            )
        else:
            plans = [
                DeliveryPlan.model_validate(piece)
                for piece in plan_text(
                    text,
                    parsed_options,
                    plain=event.kind == 'notice' or isinstance(card_notice, dict),
                )
            ]
        controller = metadata.get('interaction')
        if isinstance(controller, str):
            plans = [
                plan.model_copy(
                    update={'payload': plan.payload | {'_interaction': controller}},
                )
                for plan in plans
            ]
        expiry = body.get('expires_at')
        if isinstance(expiry, str):
            plans = [
                plan.model_copy(
                    update={'payload': plan.payload | {'expires_at': expiry}},
                )
                for plan in plans
            ]
        return await self.enqueue(event.id, plans, destination=(channel, chat))

    async def root(self, event: UUID) -> EventRecord:
        seen = set[UUID]()
        while event not in seen:
            seen.add(event)
            record = await self.session.get(EventRecord, event)
            if record is None:
                raise LookupError('Target event not found')
            metadata = (
                record.body.get('delivery', {}) if isinstance(record.body, dict) else {}
            )
            physical = metadata.get('target') if isinstance(metadata, dict) else None
            if record.target_id is None and not physical:
                return record
            parent = UUID(physical) if isinstance(physical, str) else record.target_id
            if parent is None:
                return record
            event = parent
        raise ValueError('Cyclic delivery target')

    async def controller(self, event: UUID) -> Event | None:
        root = await self.root(event)
        rows = await self.session.scalars(
            select(EventRecord)
            .where(or_(EventRecord.id == root.id, EventRecord.target_id == root.id))
            .order_by(EventRecord.seq),
        )
        current = Event.model_validate(root) if root.kind == 'card' else None
        if current is None:
            parts = await self.for_event(root.id)
            legacy = parts[0].delivery if parts else {}
            identifier = legacy.get('interaction_id')
            if legacy.get('legacy') is True and isinstance(identifier, str):
                body = root.body if isinstance(root.body, dict) else {}
                current = Event.model_validate(root).model_copy(
                    update={
                        'interaction_id': UUID(identifier),
                        'body': body | {'delivery': legacy},
                    },
                )
        for row in rows:
            if row.kind == 'card':
                current = Event.model_validate(row)
            metadata = (
                row.body.get('delivery', {}) if isinstance(row.body, dict) else {}
            )
            if isinstance(metadata, dict) and metadata.get('controller_set') is True:
                identifier = metadata.get('interaction')
                record = (
                    await self.session.scalar(
                        select(EventRecord).where(
                            EventRecord.kind == 'card',
                            EventRecord.interaction_id == UUID(identifier),
                        ),
                    )
                    if isinstance(identifier, str)
                    else None
                )
                current = Event.model_validate(record) if record is not None else None
        return current

    async def message_parts(self, event: UUID) -> tuple[Delivery, ...]:
        root = await self.root(event)
        base = (
            select(EventRecord.id, EventRecord.seq, EventRecord.target_id)
            .where(EventRecord.id == root.id)
            .cte(name='event_family', recursive=True)
        )
        child = aliased(EventRecord)
        family_cte = base.union_all(
            select(child.id, child.seq, child.target_id).where(
                child.target_id == base.c.id,
            ),
        )
        family_rows = (
            await self.session.execute(
                select(
                    family_cte.c.id,
                    family_cte.c.seq,
                    family_cte.c.target_id,
                ).order_by(family_cte.c.seq),
            )
        ).all()
        if not family_rows:
            return ()
        family_ids = [row.id for row in family_rows]
        message_rows = list(
            await self.session.scalars(
                select(EventMessageRecord)
                .where(EventMessageRecord.event_id.in_(family_ids))
                .order_by(EventMessageRecord.event_id, EventMessageRecord.part),
            ),
        )
        by_event = dict[UUID, list[Delivery]]()
        for msg in message_rows:
            by_event.setdefault(msg.event_id, []).append(Delivery.model_validate(msg))
        parts = list[Delivery]()
        for row_id, _seq, row_target_id in family_rows:
            for row in by_event.get(row_id, ()):
                if row.direction == 'in' and row.status == 'received':
                    parts.append(row)
                    continue
                if (
                    row.delivery.get('operation', 'message') in ('message', 'artifact')
                    and row.direction == 'out'
                ):
                    parts.append(row)
                elif row.plan.operation == 'delete' and row.status != 'failed':
                    target = row.plan.payload.get('_target_event') or str(
                        row_target_id,
                    )
                    target_part = row.plan.target_part
                    remaining = list[Delivery](
                        [
                            part
                            for part in parts
                            if (str(part.event_id), part.part) != (target, target_part)
                        ],
                    )
                    parts = remaining
        return tuple(parts)

    async def prepare(
        self,
        delivery: Delivery,
        *,
        run_status: Callable[[UUID], Awaitable[str | None]] | None = None,
    ) -> dict[str, JsonValue]:
        plan = delivery.plan
        payload = dict(plan.payload)
        event = await self.session.get(EventRecord, delivery.event_id)
        if event is None:
            raise DeliveryError('EventMissing')
        if plan.operation in ('edit', 'delete', 'reaction', 'actions'):
            target = payload.pop('_target_event', None)
            identifier = UUID(target) if isinstance(target, str) else event.target_id
            row = await self.session.scalar(
                select(EventMessageRecord).where(
                    EventMessageRecord.event_id == identifier,
                    EventMessageRecord.part == plan.target_part,
                ),
            )
            if row is None or row.external_message_id is None:
                raise DeliveryError('TargetUnavailable')
            payload['message_id'] = row.external_message_id
        # NOTE: agent answers keep reply_to_id as lineage but, as in v0.13, do not quote
        if (
            delivery.part == 0
            and event.reply_to_id is not None
            and event.author != 'agent'
            and 'reply_parameters' not in payload
        ):
            target = next(
                (
                    part
                    for part in await self.for_event(event.reply_to_id)
                    if part.external_message_id
                ),
                None,
            )
            if target:
                payload['reply_parameters'] = {
                    'message_id': target.external_message_id,
                    'allow_sending_without_reply': True,
                }
        interaction = payload.pop('_interaction', None)
        if interaction is None and event.target_id is not None:
            owner = await self.controller(event.target_id)
            interaction = (
                str(owner.interaction_id)
                if owner is not None and owner.interaction_id is not None
                else None
            )
        if interaction is None and event.interaction_id is not None:
            interaction = str(event.interaction_id)
        markup = payload.get('reply_markup')
        actionable = _has_interaction_button(markup)
        if actionable and isinstance(interaction, str):
            status = (
                await self.session.execute(
                    sql_text(
                        'SELECT status, expires_at FROM interaction WHERE id = :id',
                    ),
                    {'id': UUID(interaction)},
                )
            ).first()
            if (
                status is None
                or status.status != 'pending'
                or status.expires_at <= await self._now()
            ):
                payload['reply_markup'] = {'inline_keyboard': []}
        if payload.get('reply_markup') and event.agent_run_id is not None:
            if run_status is None:
                raise RuntimeError('Run delivery status provider is required')
            status = await run_status(event.agent_run_id)
            if status not in ('queued', 'running', 'waiting_for_input'):
                payload['reply_markup'] = {'inline_keyboard': []}
        payload.pop('expires_at', None)
        payload['chat_id'] = delivery.external_chat_id
        # NOTE: Telegram finds a message to change by its id alone, whatever its topic
        if plan.operation in ('message', 'artifact'):
            thread_key = await self.session.scalar(
                select(EventConversationRecord.thread_key).where(
                    EventConversationRecord.id == event.conversation_id,
                ),
            )
            if thread_key:
                if not re.fullmatch(r'[1-9][0-9]{0,18}', thread_key):
                    raise DeliveryError('ThreadInvalid')
                payload['message_thread_id'] = int(thread_key)
        return payload

    async def for_event(self, event: UUID) -> tuple[Delivery, ...]:
        rows = await self.session.scalars(
            select(EventMessageRecord)
            .where(EventMessageRecord.event_id == event)
            .order_by(EventMessageRecord.part)
            .execution_options(populate_existing=True),
        )
        return tuple(Delivery.model_validate(row) for row in rows)

    async def receipt_status(self, event: UUID) -> DeliveryReceipt:
        rows = await self.for_event(event)
        status = (
            'failed'
            if any(row.status == 'failed' for row in rows)
            else 'pending'
            if any(row.status in ('pending', 'sending') for row in rows)
            else 'sent'
        )
        return DeliveryReceipt(
            status=status,
            external_message_id=next(
                (
                    row.external_message_id
                    for row in reversed(rows)
                    if row.external_message_id
                ),
                None,
            )
            if status != 'pending'
            else None,
        )

    async def receipt_queue(self, event: UUID) -> tuple[Delivery, ...]:
        target = aliased(EventRecord)
        segment = aliased(EventConversationRecord)
        destination = aliased(ConversationRecord)
        rows = await self.session.scalars(
            select(EventMessageRecord)
            .join(EventRecord, EventMessageRecord.event_id == EventRecord.id)
            .join(
                EventConversationRecord,
                EventRecord.conversation_id == EventConversationRecord.id,
            )
            .join(target, target.id == event)
            .join(segment, target.conversation_id == segment.id)
            .join(destination, segment.chat_id == destination.id)
            .where(
                EventMessageRecord.channel == destination.channel,
                EventMessageRecord.external_chat_id == destination.chat_id,
                EventMessageRecord.direction == 'out',
                EventMessageRecord.status.in_(('pending', 'sending')),
                tuple_(
                    EventConversationRecord.started_at,
                    EventConversationRecord.id,
                    EventRecord.seq,
                )
                <= tuple_(segment.started_at, segment.id, target.seq),
            )
            .order_by(
                EventConversationRecord.started_at,
                EventConversationRecord.id,
                EventRecord.seq,
                EventMessageRecord.part,
            )
            .execution_options(populate_existing=True),
        )
        return tuple(Delivery.model_validate(row) for row in rows)

    async def _destination(self, event: UUID) -> tuple[str, str]:
        row = (
            await self.session.execute(
                select(ConversationRecord.channel, ConversationRecord.chat_id)
                .join(
                    EventConversationRecord,
                    EventConversationRecord.chat_id == ConversationRecord.id,
                )
                .join(
                    EventRecord,
                    EventRecord.conversation_id == EventConversationRecord.id,
                )
                .where(EventRecord.id == event)
                .with_for_update(key_share=True, of=EventRecord),
            )
        ).one()
        return cast(str, row.channel), cast(str, row.chat_id)

    async def enqueue(
        self,
        event: UUID,
        plans: Sequence[DeliveryPlan],
        *,
        destination: tuple[str, str] | None = None,
    ) -> tuple[Delivery, ...]:
        if len(plans) > 32768:
            raise ValueError('Too many delivery parts')
        async with self.session.begin_nested():
            channel, chat = (
                destination
                if destination is not None
                else await self._destination(event)
            )
            existing = tuple(
                row
                for row in await self.for_event(event)
                if 'duplicate_of' not in row.delivery
            )
            if existing:
                if len(existing) != len(plans) or any(
                    row.direction != 'out' or row.plan != plan
                    for row, plan in zip(existing, plans, strict=False)
                ):
                    raise ValueError('Event already has a different delivery plan')
                return existing
            if plans:
                values = [
                    {
                        'id': self.guid.generate(),
                        'event_id': event,
                        'part': part,
                        'channel': channel,
                        'external_chat_id': chat,
                        'direction': 'out',
                        'status': 'pending',
                        'delivery': plan.model_dump(mode='json'),
                    }
                    for part, plan in enumerate(plans)
                ]
                await self.session.execute(
                    insert(EventMessageRecord)
                    .values(values)
                    .on_conflict_do_nothing(index_elements=['event_id', 'part']),
                )
            rows = tuple(
                row
                for row in await self.for_event(event)
                if 'duplicate_of' not in row.delivery
            )
            if len(rows) != len(plans) or any(
                row.direction != 'out' or row.plan != plan
                for row, plan in zip(rows, plans, strict=False)
            ):
                raise ValueError('Event already has a different delivery plan')
            schedule_signal(self.session, f'outbox:{channel}')
            return rows

    async def record_receipt(
        self,
        event: UUID,
        external: str,
        metadata: dict[str, JsonValue] | None = None,
    ) -> Delivery:
        existing = await self.lookup(*(await self._destination(event)), external)
        if existing is not None:
            if existing.event_id != event:
                raise ValueError('Receipt belongs to another event')
            if metadata:
                await self.session.execute(
                    update(EventMessageRecord)
                    .where(EventMessageRecord.id == existing.id)
                    .values(delivery=existing.delivery | metadata),
                )
            return existing
        parts = await self.for_event(event)
        pending = next(
            (
                row
                for row in parts
                if row.direction == 'out' and row.status == 'pending'
            ),
            None,
        )
        if pending is not None:
            await self.session.execute(
                update(EventMessageRecord)
                .where(EventMessageRecord.id == pending.id)
                .values(
                    status='sent',
                    external_message_id=external,
                    sent_at=func.clock_timestamp(),
                    delivery=pending.delivery | (metadata or {}),
                ),
            )
        else:
            channel, chat = await self._destination(event)
            self.session.add(
                EventMessageRecord(
                    id=self.guid.generate(),
                    event_id=event,
                    part=max((row.part for row in parts), default=-1) + 1,
                    channel=channel,
                    external_chat_id=chat,
                    direction='out',
                    status='sent',
                    external_message_id=external,
                    sent_at=await self._now(),
                    delivery={'operation': 'message', 'payload': {}} | (metadata or {}),
                ),
            )
            await self.session.flush()
        result = await self.lookup(*(await self._destination(event)), external)
        if result is None:
            raise LookupError('Receipt missing')
        return result

    async def received(self, event: UUID, external: str) -> Delivery:
        channel, chat = await self._destination(event)
        await self.session.execute(
            insert(EventMessageRecord)
            .values(
                id=self.guid.generate(),
                event_id=event,
                part=0,
                direction='in',
                channel=channel,
                external_chat_id=chat,
                external_message_id=external,
                status='received',
            )
            .on_conflict_do_nothing(),
        )
        row = await self.lookup(channel, chat, external)
        if row is not None and row.event_id != event and row.direction == 'in':
            placeholder = await self.session.get(EventRecord, row.event_id)
            if (
                placeholder is not None
                and isinstance(placeholder.body, dict)
                and placeholder.body.get('non_replay') is True
            ):
                await self.session.execute(
                    update(EventMessageRecord)
                    .where(EventMessageRecord.id == row.id)
                    .values(event_id=event, part=0),
                )
                return row.model_copy(update={'event_id': event, 'part': 0})
        if row is None or row.event_id != event or row.direction != 'in':
            raise ValueError('Inbound message already maps to a different event')
        return row

    async def lookup(self, channel: str, chat: str, external: str) -> Delivery | None:
        row = await self.session.scalar(
            select(EventMessageRecord)
            .where(
                EventMessageRecord.channel == channel,
                EventMessageRecord.external_chat_id == chat,
                EventMessageRecord.external_message_id == external,
            )
            .execution_options(populate_existing=True),
        )
        return Delivery.model_validate(row) if row is not None else None

    async def claim(self, channel: str) -> Delivery | None:
        message = EventMessageRecord
        older = aliased(EventMessageRecord)
        event = aliased(EventRecord)
        conversation = aliased(EventConversationRecord)
        predecessors = (
            select(older.id)
            .join(event, older.event_id == event.id)
            .join(conversation, event.conversation_id == conversation.id)
            .where(
                older.channel == message.channel,
                older.external_chat_id == message.external_chat_id,
                older.direction == 'out',
                older.status.in_(('pending', 'sending')),
                tuple_(conversation.started_at, conversation.id, event.seq, older.part)
                < tuple_(
                    EventConversationRecord.started_at,
                    EventConversationRecord.id,
                    EventRecord.seq,
                    message.part,
                ),
            )
            .correlate(message, EventRecord, EventConversationRecord)
        )
        skipped = set[str]()
        while True:
            async with self.session.begin_nested() as reservation:
                row = await self.session.scalar(
                    select(message)
                    .join(EventRecord, message.event_id == EventRecord.id)
                    .join(
                        EventConversationRecord,
                        EventRecord.conversation_id == EventConversationRecord.id,
                    )
                    .where(
                        message.channel == channel,
                        message.external_chat_id.not_in(skipped),
                        message.direction == 'out',
                        message.status.in_(('pending', 'sending')),
                        or_(
                            message.next_attempt_at.is_(None),
                            message.next_attempt_at <= func.clock_timestamp(),
                        ),
                        ~exists(predecessors),
                    )
                    .order_by(
                        EventConversationRecord.started_at,
                        EventConversationRecord.id,
                        EventRecord.seq,
                        message.part,
                    )
                    .limit(1)
                    .with_for_update(key_share=True, skip_locked=True, of=message)
                    .execution_options(populate_existing=True),
                )
                if row is None:
                    return None
                active = (
                    message.channel == channel,
                    message.external_chat_id == row.external_chat_id,
                    message.direction == 'out',
                    message.status.in_(('pending', 'sending')),
                )
                expected = set(
                    await self.session.scalars(select(message.id).where(*active)),
                )
                locked = set(
                    await self.session.scalars(
                        select(message.id)
                        .where(*active)
                        .order_by(message.id)
                        .with_for_update(key_share=True, skip_locked=True),
                    ),
                )
                busy = await self.session.scalar(
                    select(
                        exists().where(
                            *active,
                            message.id != row.id,
                            message.status == 'sending',
                            message.next_attempt_at > func.clock_timestamp(),
                        ),
                    ),
                )
                if locked != expected or busy:
                    skipped.add(row.external_chat_id)
                    await reservation.rollback()
                    continue
                if row.status == 'sending' and cast(
                    dict[str, JsonValue],
                    row.delivery,
                ).get('operation') in (
                    'message',
                    'artifact',
                ):
                    # NOTE: Telegram lacks idempotency keys; never resend what may have landed
                    row.ambiguous_replays = 1
                    await self.session.flush()
                    await self._permanent(row.event_id, row.part, 'RecoveryUncertain')
                    continue
                if row.attempts >= MAX_ATTEMPTS:
                    await self._permanent(row.event_id, row.part, 'RecoveryExhausted')
                    continue
                now = await self._now()
                try:
                    plan = Delivery.model_validate(row).plan
                    lease = plan.lease
                    expires = plan.payload.get('expires_at')
                    expiry = (
                        datetime.fromisoformat(expires)
                        if isinstance(expires, str)
                        else None
                    )
                    if expiry is not None and expiry.tzinfo is None:
                        raise ValueError('Delivery expiry needs a time zone')
                except ValueError, TypeError, OverflowError:
                    await self._permanent(row.event_id, row.part, 'InvalidPayload')
                    continue
                if expiry is not None and expiry <= now:
                    await self._permanent(row.event_id, row.part, 'Expired')
                    continue
                if plan.operation in ('edit', 'delete', 'reaction', 'actions'):
                    target = await self.session.scalar(
                        select(EventRecord.target_id).where(
                            EventRecord.id == row.event_id,
                        ),
                    )
                    explicit_target = plan.payload.get('_target_event')
                    if isinstance(explicit_target, str):
                        target = UUID(explicit_target)
                    target_status = await self.session.scalar(
                        select(EventMessageRecord.status).where(
                            EventMessageRecord.event_id == target,
                            EventMessageRecord.part == plan.target_part,
                        ),
                    )
                    if target_status not in ('sent', 'received'):
                        await self._permanent(
                            row.event_id,
                            row.part,
                            'TargetUnavailable',
                        )
                        continue
                row.status = 'sending'
                row.claim_token = self.guid.generate()
                row.attempts += 1
                row.next_attempt_at = now + lease
                await self.session.flush()
                return Delivery.model_validate(row)

    async def _now(self) -> datetime:
        result = await self.session.execute(select(func.clock_timestamp()))
        return cast(datetime, result.scalar_one())

    @staticmethod
    def _claimed(delivery: Delivery) -> tuple[ColumnElement[bool], ...]:
        return (
            EventMessageRecord.id == delivery.id,
            EventMessageRecord.status == 'sending',
            EventMessageRecord.claim_token == delivery.claim_token,
        )

    async def release(self, delivery: Delivery) -> bool:
        row = await self.session.scalar(
            update(EventMessageRecord)
            .where(*self._claimed(delivery))
            .values(
                status='pending',
                claim_token=None,
                next_attempt_at=None,
                attempts=EventMessageRecord.attempts - 1,
            )
            .returning(EventMessageRecord.id),
        )
        return row is not None

    async def expire_claim(self, delivery: Delivery) -> bool:
        row = await self.session.scalar(
            update(EventMessageRecord)
            .where(*self._claimed(delivery))
            .values(
                next_attempt_at=func.clock_timestamp(),
            )
            .returning(EventMessageRecord.id),
        )
        return row is not None

    async def complete(self, delivery: Delivery, external: str | None) -> bool:
        identifier = await self.session.scalar(
            update(EventMessageRecord)
            .where(*self._claimed(delivery))
            .values(
                status='sent',
                external_message_id=external,
                sent_at=func.clock_timestamp(),
                claim_token=None,
                next_attempt_at=None,
                last_error=None,
            )
            .returning(EventMessageRecord.id),
        )
        if identifier is None and external is not None:
            await self._late_success(delivery, external)
        return identifier is not None

    async def _late_success(self, delivery: Delivery, external: str) -> None:
        await self.session.scalar(
            select(EventMessageRecord.id)
            .where(EventMessageRecord.event_id == delivery.event_id)
            .order_by(EventMessageRecord.part)
            .limit(1)
            .with_for_update(key_share=True),
        )
        primary = await self.session.scalar(
            select(EventMessageRecord)
            .where(EventMessageRecord.id == delivery.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True),
        )
        if primary is None:
            return
        existing = await self.lookup(
            delivery.channel,
            delivery.external_chat_id,
            external,
        )
        if existing is not None:
            if existing.event_id != delivery.event_id:
                raise ValueError('External message already belongs to another event')
            return
        if primary.status != 'sent':
            now = await self._now()
            primary.status = 'sent'
            primary.external_message_id = external
            primary.sent_at = now
            primary.claim_token = None
            primary.next_attempt_at = None
            primary.last_error = None
            await self.session.flush()
            await self.session.execute(
                update(EventMessageRecord)
                .where(
                    EventMessageRecord.event_id == delivery.event_id,
                    EventMessageRecord.part > delivery.part,
                    EventMessageRecord.status == 'failed',
                    EventMessageRecord.last_error
                    == f'PrecedingPartFailed_{delivery.part}',
                )
                .values(status='pending', last_error=None),
            )
            return
        part = await self.session.scalar(
            select(func.max(EventMessageRecord.part)).where(
                EventMessageRecord.event_id == delivery.event_id,
            ),
        )
        if part is None:
            return
        self.session.add(
            EventMessageRecord(
                id=self.guid.generate(),
                event_id=delivery.event_id,
                part=part + 1,
                direction='out',
                channel=delivery.channel,
                external_chat_id=delivery.external_chat_id,
                external_message_id=external,
                status='sent',
                sent_at=await self._now(),
                delivery=delivery.delivery | {'duplicate_of': str(delivery.id)},
            ),
        )
        await self.session.flush()

    async def fail(
        self,
        delivery: Delivery,
        error: DeliveryError,
        *,
        jitter: float,
    ) -> bool:
        row = await self.session.scalar(
            select(EventMessageRecord)
            .where(*self._claimed(delivery))
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True),
        )
        if row is None:
            return False
        if error.ambiguous:
            row.ambiguous_replays = 1
            await self.session.flush()
        if row.attempts >= MAX_ATTEMPTS or error.ambiguous or not error.retryable:
            await self._permanent(row.event_id, row.part, error.code)
            return True
        next_attempt = await self._now() + retry_delay(
            row.attempts,
            jitter=jitter,
            retry_after=error.retry_after,
        )
        row.status = 'pending'
        row.claim_token = None
        row.last_error = error.code
        row.next_attempt_at = next_attempt
        await self.session.flush()
        return True

    async def _permanent(self, event: UUID, part: int, error: str) -> None:
        logger.warning('Delivery failed for good', event_id=str(event), error=error)
        rows = await self.for_event(event)
        artifact = next(
            (
                row
                for row in rows
                if row.part == part
                and row.delivery.get('operation') == 'artifact'
                and row.status != 'failed'
            ),
            None,
        )
        if artifact is not None:
            from app.features.conversations.events import EventDraft

            from .events import EventRepository

            source = await self.session.get(EventRecord, event)
            if source is not None:
                payload = artifact.delivery.get('payload')
                name = payload.get('name') if isinstance(payload, dict) else None
                blob = await self.session.scalar(
                    select(EventBlobRecord.blob_id).where(
                        EventBlobRecord.event_id == event,
                        EventBlobRecord.position == 0,
                    ),
                )
                failure = artifact_failure_notice(
                    name if isinstance(name, str) else None,
                    str(blob) if blob else None,
                    too_large=error == 'ArtifactTooLarge',
                )
                await EventRepository(
                    self.session,
                    self.guid,
                    await self._now(),
                ).append(
                    source.conversation_id,
                    [
                        EventDraft(
                            kind='notice',
                            author='system',
                            target_id=event,
                            body={
                                **notice_body(failure),
                                'non_replay': True,
                            },
                        ),
                    ],
                )
        await self.session.execute(
            update(EventMessageRecord)
            .where(
                EventMessageRecord.event_id == event,
                EventMessageRecord.part > part,
                EventMessageRecord.direction == 'out',
                EventMessageRecord.status.in_(('pending', 'sending')),
            )
            .values(
                status='failed',
                claim_token=None,
                next_attempt_at=None,
                last_error=f'PrecedingPartFailed_{part}',
            ),
        )
        await self.session.execute(
            update(EventMessageRecord)
            .where(
                EventMessageRecord.event_id == event,
                EventMessageRecord.part == part,
                EventMessageRecord.direction == 'out',
                EventMessageRecord.status.in_(('pending', 'sending')),
            )
            .values(
                status='failed',
                claim_token=None,
                next_attempt_at=None,
                last_error=error,
            ),
        )
