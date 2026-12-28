import asyncio
import hashlib
import json
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.channels import CommandPrivacyContract, MessageOptions
from app.contracts.runs import STOPPED, LocalRunsContract, RunStreamContract
from app.core.channels import conversation_channel, conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.core.exceptions import InvalidRequestError, UnauthorizedError
from app.core.targets import TargetScope
from app.features.agents.contracts import TranscriptServiceContract, TurnServiceContract
from app.features.agents.entities import (
    TurnPrompt,
    TurnRequest,
)
from app.features.blobs.contracts import BlobServiceContract
from app.features.channels.config import CHANNELS
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.providers import (
    ConversationRecord,
    DeliveryRepository,
    Event,
    EventBlobRecord,
    EventConversationRecord,
    EventDraft,
    EventOwnershipRepository,
    EventRecord,
    EventRepository,
    bind_conversation,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.entities import Choice, InteractionSpec
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.providers import InteractionRepository
from app.features.runs.providers import RunRepository
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock
from lib.temporal import ClockContract

from .attachments import AttachmentIntake
from .conversation_http import ConversationHTTP
from .conversation_schemas import event_view
from .event_auth import EventPrincipal
from .event_reply import RunStreamReply
from .event_schemas import CreateEvent, DeliveryReceipt, EventReceipt, Revision, RunLink
from .exceptions import (
    ConversationBusyError,
    ForbiddenAgentError,
    ForbiddenTargetError,
    InvalidAttachmentError,
    MessageMutationBusyError,
    MessageNotFoundError,
    UnroutableRequestError,
)
from .model_options import validate_options
from .receipts import MessageReceipts
from .repositories import PushRepository
from .routing import routing_policy
from .schemas import PushMessageRequest


class EventHTTP:
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        identities: IdentityResolutionServiceContract,
        anchors: InteractionAnchorServiceContract,
        intake: AttachmentIntake,
        blobs: BlobServiceContract,
        redis: RedisContract,
        turns: TurnServiceContract,
        transcript: TranscriptServiceContract,
        runs: LocalRunsContract,
        stream: RunStreamContract,
        privacy: CommandPrivacyContract,
        *,
        logger: Logger,
    ) -> None:
        self.database, self.guid, self.clock, self.config = (
            database,
            guid,
            clock,
            config,
        )
        self.identities, self.anchors, self.intake, self.blobs = (
            identities,
            anchors,
            intake,
            blobs,
        )
        self.redis, self.turns, self.transcript, self.runs, self.stream = (
            redis,
            turns,
            transcript,
            runs,
            stream,
        )
        self.privacy, self.logger = privacy, logger
        self.tasks = set[asyncio.Task[None]]()
        self.locks = set[RedisLock]()

    def history(self, session: AsyncSession, client: ApiClient) -> ConversationHTTP:
        return ConversationHTTP(
            session,
            self.guid,
            self.clock,
            self.config,
            client,
            self.anchors,
            self.identities,
            self.privacy,
        )

    def namespace(self, principal: EventPrincipal, operation: str, target: str) -> str:
        value = json.dumps(
            [principal.identity, principal.client.asserted_user, operation, target],
            separators=(',', ':'),
        )
        return 'events:v1:' + hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def fingerprint(body: object) -> str:
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(',', ':')).encode(),
        ).hexdigest()

    async def replay(
        self,
        namespace: str,
        key: str | None,
        fingerprint: str,
    ) -> EventReceipt | None:
        if key is None:
            return None
        async with self.database.session() as session:
            receipt = await PushRepository(session).lookup(namespace, key, fingerprint)
            if receipt is None:
                return None
            if not isinstance(receipt, EventReceipt):
                raise TypeError('Invalid event receipt')
            return receipt

    async def reserve(
        self,
        session: AsyncSession,
        namespace: str,
        key: str | None,
        fingerprint: str,
    ) -> EventReceipt | None:
        if key is None:
            return None
        receipt = await PushRepository(session).reserve(
            self.guid.generate(),
            namespace,
            key,
            fingerprint,
            self.clock.now(),
        )
        if receipt is not None and not isinstance(receipt, EventReceipt):
            raise TypeError('Invalid event receipt')
        return receipt

    async def finish(
        self,
        session: AsyncSession,
        namespace: str,
        key: str | None,
        receipt: EventReceipt,
    ) -> None:
        if key is not None:
            await PushRepository(session).finish(
                namespace,
                key,
                receipt,
                self.clock.now(),
            )

    async def author(
        self,
        principal: EventPrincipal,
    ) -> tuple[dict[str, JsonValue], LinkedPrincipal | None]:
        if principal.run is not None:
            return {'author': 'agent', 'agent': principal.run.agent}, None
        client = principal.client
        if client.asserted_user is None:
            return {'author': 'service', 'api_key': client.key}, None
        who = await self.identities.resolve('http', client.key, client.asserted_user)
        return {
            'author': 'user',
            'account_id': str(who.user_id)
            if isinstance(who, LinkedPrincipal)
            else None,
            'actor_external_id': who.stable_key
            if not isinstance(who, LinkedPrincipal)
            else None,
            'actor_name': who.display_name
            if isinstance(who, LinkedPrincipal)
            else None,
        }, who if isinstance(who, LinkedPrincipal) else None

    async def check_attempt(
        self,
        session: AsyncSession,
        principal: EventPrincipal,
    ) -> None:
        if principal.token is not None:
            run = await RunRepository(session, self.guid).event_credential(
                principal.token,
                self.clock.now(),
                lock=True,
            )
            if run is None or principal.run is None or run.id != principal.run.id:
                raise UnauthorizedError(
                    'Attempt credential expired',
                    headers={'WWW-Authenticate': 'Bearer'},
                )

    async def view(
        self,
        session: AsyncSession,
        event: Event,
        principal: EventPrincipal,
        operation: Literal[
            'message',
            'revision',
            'retraction',
            'reaction',
            'cancellation',
        ] = 'message',
        root: UUID | None = None,
        status: str | None = None,
        run: UUID | None = None,
    ) -> EventReceipt:
        history = self.history(session, principal.client)
        await history._record(event.conversation_id)
        masked = event.id in await history._masked([event])
        blobs = list(
            await session.scalars(
                select(EventBlobRecord.blob_id)
                .where(EventBlobRecord.event_id == event.id)
                .order_by(EventBlobRecord.position),
            ),
        )
        delivery = DeliveryRepository(session, self.guid)
        rows = await delivery.for_event(event.id)
        receipt = None
        if rows:
            state = await delivery.receipt_status(event.id)
            receipt = DeliveryReceipt(
                anchor_id=root or event.id,
                delivery_event_id=event.id,
                delivery_status=state.status,
                external_message_id=state.external_message_id,
                operation=operation,
                status=status,
                interaction_id=event.interaction_id,
            )
        return EventReceipt(
            event=event_view(
                event.model_copy(update={'body': {'sensitive': True}})
                if masked
                else event,
                blobs,
                privacy=self.privacy,
            ),
            receipt=receipt,
            run=RunLink(id=run, url=f'/v1/runs/{run}') if run else None,
        )

    async def get(self, identifier: UUID, principal: EventPrincipal) -> EventReceipt:
        async with self.database.session() as session:
            row = await session.get(EventRecord, identifier)
            if row is None:
                raise MessageNotFoundError('Event not found')
            if (
                principal.run is not None
                and principal.run.conversation_id != row.conversation_id
            ):
                raise MessageNotFoundError('Event not found')
            await self.check_attempt(session, principal)
            operation = {
                'revision': 'revision',
                'retraction': 'retraction',
                'reaction': 'reaction',
            }.get(row.kind, 'message')
            root = await DeliveryRepository(session, self.guid).root(row.id)
            from typing import cast

            receipt = await self.view(
                session,
                Event.model_validate(row),
                principal,
                cast(
                    Literal[
                        'message',
                        'revision',
                        'retraction',
                        'reaction',
                        'cancellation',
                    ],
                    operation,
                ),
                root.id,
                {
                    'revision': 'updated',
                    'retraction': 'deleted',
                    'reaction': 'updated',
                }.get(row.kind),
                row.agent_run_id,
            )
            refreshed = await MessageReceipts(self.guid).refresh(session, receipt)
            if not isinstance(refreshed, EventReceipt):
                raise TypeError('Invalid event receipt')
            return refreshed

    async def create(
        self,
        body: CreateEvent,
        principal: EventPrincipal,
        key: str | None,
    ) -> tuple[EventReceipt, bool]:
        client = principal.client
        if body.model is not None and body.model not in client.models:
            raise ForbiddenTargetError('API key may not select this model')
        if body.agent is not None and body.agent not in client.agents:
            raise ForbiddenAgentError('API key may not target this agent')
        if (
            body.respond
            and body.agent is None
            and client.agent is None
            and client.routing is None
        ):
            raise UnroutableRequestError('No agent or router is configured')
        if body.respond and (principal.run is not None or client.run_executors is None):
            raise ForbiddenTargetError(
                'This credential may not request an agent response',
            )
        if principal.run is not None and body.kind != 'message':
            raise ForbiddenTargetError('Attempt credentials may only append messages')
        channels = (
            frozenset(self.config.section(CHANNELS).root)
            if CHANNELS.key in self.config.sections
            else frozenset()
        )
        target = TargetScope(client, channels).target(
            body.target.channel if body.target else None,
            body.target.chat if body.target else None,
        )
        if target.public_channel != 'http' and target.chat is None:
            raise InvalidRequestError('External target requires chat')
        if target.chat is None:
            raise InvalidRequestError('Target chat is required')
        namespace = self.namespace(
            principal,
            'create',
            '',
        )
        fingerprint = self.fingerprint(
            {
                'request': body.model_dump(mode='json'),
                'channel': target.channel,
                'chat': target.chat,
            },
        )
        replay = await self.replay(namespace, key, fingerprint)
        if replay is not None:
            return replay, True
        identity, linked = await self.author(principal)
        thread_key = body.target.thread_key if body.target else ''
        if body.respond and body.target and body.target.conversation_id is not None:
            async with self.database.session() as session:
                segment, _ = await self.history(session, client)._record(
                    body.target.conversation_id,
                )
                thread_key = segment.thread_key
        lock = (
            RedisLock(
                self.redis,
                conversation_lock_key(target.channel, target.chat, thread_key),
                ttl=timedelta(seconds=30),
                logger=self.logger,
            )
            if body.respond
            else None
        )
        if lock is not None and not await lock.acquire():
            if key is not None:
                replay = await self.replay(namespace, key, fingerprint)
                if replay is not None:
                    return replay, True
            raise ConversationBusyError('Conversation is already answering')
        try:
            async with AsyncExitStack() as leases:
                if lock is not None:
                    await leases.enter_async_context(lock.renew())
                return await self._create(
                    body,
                    principal,
                    namespace,
                    key,
                    fingerprint,
                    target.channel,
                    target.chat,
                    identity,
                    lock,
                    linked,
                    thread_key,
                )
        finally:
            if lock is not None and lock not in self.locks:
                await asyncio.shield(lock.release())

    async def _create(
        self,
        body: CreateEvent,
        principal: EventPrincipal,
        namespace: str,
        key: str | None,
        fingerprint: str,
        channel: str,
        chat: str,
        identity: dict[str, JsonValue],
        lock: RedisLock | None,
        linked: LinkedPrincipal | None,
        thread_key: str = '',
    ) -> tuple[EventReceipt, bool]:
        carried = await self.intake.take(principal.client, body.attachments)
        if not isinstance(carried, tuple):
            raise carried
        if body.attachments and not body.text and not carried:
            raise InvalidAttachmentError('nothing in this request could be read')
        account, name = identity.get('account_id'), identity.get('actor_name')
        prompt = TurnPrompt(
            text=body.text,
            actor=linked.stable_key
            if linked is not None
            else str(
                identity.get('actor_external_id') or f'service:{principal.client.key}',
            ),
            handle=linked.handle if linked is not None else None,
            memory_scope=linked.memory_scope if linked is not None else None,
            bindings=linked.bindings if linked is not None else (),
            exclusive_bindings=linked.exclusive_bindings if linked is not None else (),
            account=account if isinstance(account, str) else None,
            display_name=name if isinstance(name, str) else None,
            attachments=carried,
        )
        request = TurnRequest(
            channel=channel,
            chat=chat,
            thread_key=thread_key,
            policy=routing_policy(
                body.agent or principal.client.agent,
                principal.client,
            ),
            prompts=(prompt,),
            denied_tools=principal.client.denied_tools,
            model=body.model,
            effort=body.effort,
            max_completion_tokens=body.max_completion_tokens,
        )
        snapshot = None
        if body.respond:
            async with self.database.session() as session:
                chosen = body.target.conversation_id if body.target else None
                if chosen is not None:
                    current, record = await self.history(
                        session,
                        principal.client,
                    )._record(chosen)
                    if (record.channel, record.chat_id) != (channel, chat):
                        raise MessageNotFoundError('Conversation not found')
                else:
                    current = await session.scalar(
                        select(EventConversationRecord)
                        .join(
                            ConversationRecord,
                            EventConversationRecord.chat_id == ConversationRecord.id,
                        )
                        .where(
                            ConversationRecord.channel == channel,
                            ConversationRecord.chat_id == chat,
                            EventConversationRecord.thread_key == thread_key,
                            EventConversationRecord.ended_at.is_(None),
                        ),
                    )
                if current is not None:
                    snapshot = (current.id, current.last_seq)
        if snapshot is not None:
            request = request.model_copy(update={'conversation_id': snapshot[0]})
        plan = await self.turns.plan(request) if body.respond else None
        if plan is not None and (body.model is not None or body.effort is not None):
            validate_options(self.config, plan.origin.agent, plan.request)
        execution_request = None
        async with self.database.transaction() as session:
            replay = await self.reserve(session, namespace, key, fingerprint)
            if replay is not None:
                return replay, True
            history = self.history(session, principal.client)
            chosen = body.target.conversation_id if body.target else None
            if principal.run is not None:
                if chosen is not None and chosen != principal.run.conversation_id:
                    raise MessageNotFoundError('Conversation not found')
                chosen = principal.run.conversation_id
            if chosen is not None:
                segment, record = await history._record(chosen, lock=True)
                if (record.channel, record.chat_id) != (channel, chat):
                    raise MessageNotFoundError('Conversation not found')
            else:
                chat_id = await self.anchors.prepare(session, channel, chat)
                segment = await bind_conversation(
                    session,
                    self.guid,
                    chat_id,
                    self.clock.now(),
                    thread_key=thread_key,
                )
            if segment.ended_at is not None and principal.run is None:
                raise InvalidRequestError('Conversation is closed')
            if plan is not None and (
                (snapshot is None and segment.last_seq != 0)
                or (snapshot is not None and snapshot != (segment.id, segment.last_seq))
            ):
                raise ConversationBusyError(
                    'Conversation changed while selecting an agent',
                )
            await self.check_attempt(session, principal)
            blobs = []
            for attachment in carried:
                blob = await self.blobs.store(
                    session,
                    attachment.mime,
                    attachment.data,
                    kind=attachment.kind,
                    ttl=timedelta(days=1),
                )
                await self.blobs.grant(
                    blob.id,
                    conversation_channel(principal.client),
                    filename=attachment.name,
                    transaction=session,
                )
                blobs.append(blob.id)
            run = principal.run.id if principal.run else None
            if plan is not None:
                run = await self.runs.start(
                    plan.origin.model_copy(update={'conversation_id': segment.id}),
                    body.text,
                    source='http',
                    timeout_s=plan.timeout_s,
                    options=body.model_dump(
                        include={'model', 'effort'},
                        exclude_none=True,
                    ),
                    session=session,
                )
            content = body.model_dump(
                mode='json',
                exclude={
                    'target',
                    'respond',
                    'kind',
                    'attachments',
                    'model',
                    'effort',
                    'max_completion_tokens',
                },
            )
            content.update({'channel': channel, 'chat': chat})
            if not content.get('text') and carried:
                content['text'] = carried[0].hint
            metadata = {
                'enabled': True,
                'kind': 'external_push',
                'agent': body.agent,
                'options': {
                    name: content[name]
                    for name in ('blocks', 'actions', 'urgency', 'sensitive')
                },
            }
            root_body = {
                'text': body.text,
                'sensitive': body.sensitive,
                'context': body.context,
                'attachments': [
                    {'position': index, 'purpose': 'original'}
                    for index in range(len(blobs))
                ],
                'delivery': metadata,
                'request': content,
            }
            if identity['author'] == 'service':
                root_body['owner'] = {
                    'content': content,
                    'interaction_ids': [],
                    'interaction_id': None,
                    'closed_label': None,
                    'closed_label_code': None,
                    'deleted': False,
                }
            if body.kind == 'card':
                if principal.run is not None:
                    raise ForbiddenTargetError('Attempt cannot create API cards')
                choices = tuple(
                    Choice(label=action.label, value=action.value)
                    for action in body.actions
                    if action.kind == 'decision'
                )
                spec = InteractionSpec(
                    kind='options',
                    prompt=body.text,
                    free_text=False,
                    choices=choices,
                    links=tuple(
                        action for action in body.actions if action.kind == 'link'
                    ),
                    agent=body.agent,
                    context=body.context,
                    urgency=body.urgency,
                    sensitive=body.sensitive,
                    api_key=principal.client.key
                    if identity['author'] == 'service'
                    else None,
                    request=content,
                    chat_turn=True,
                )
                interaction, _ = await InteractionRepository(
                    session,
                    self.guid,
                    self.anchors,
                ).create(
                    channel,
                    chat,
                    spec,
                    self.clock.now(),
                    self.clock.now() + timedelta(days=1),
                    author=EventDraft.model_validate_json(json.dumps(identity)),
                    conversation_id=segment.id,
                    delivery=MessageOptions(
                        blocks=body.blocks,
                        actions=body.actions,
                        urgency=body.urgency,
                        sensitive=body.sensitive,
                    ),
                )
                row = await session.scalar(
                    select(EventRecord).where(
                        EventRecord.interaction_id == interaction.id,
                        EventRecord.kind == 'card',
                    ),
                )
                if row is None:
                    raise RuntimeError('Card has no event')
                event = Event.model_validate(row)
            else:
                draft = EventDraft.model_validate_json(
                    json.dumps(
                        {
                            **identity,
                            'agent_run_id': str(run) if run else None,
                            'body': root_body,
                            'blob_ids': [str(blob) for blob in blobs],
                        },
                    ),
                )
                drafts = [draft]
                for attachment, blob in zip(carried, blobs, strict=True):
                    drafts.append(
                        EventDraft.model_validate_json(
                            json.dumps(
                                {
                                    **identity,
                                    'agent_run_id': str(run) if run else None,
                                    'blob_ids': [str(blob)],
                                    'body': {
                                        'text': attachment.transcript
                                        or attachment.document_text
                                        or attachment.hint,
                                        'media_kind': attachment.kind,
                                        'mime': attachment.mime,
                                        'name': attachment.name,
                                        'sensitive': body.sensitive,
                                        'delivery': {'enabled': False},
                                    },
                                },
                            ),
                        ),
                    )
                events = await EventRepository(session, self.guid, self.clock).append(
                    segment.id,
                    drafts,
                )
                event = events[0]
                if plan is not None:
                    planned = plan.request.model_copy(
                        update={
                            'conversation_id': segment.id,
                            'agent_run_id': run,
                            'input_events': tuple(event.id for event in events),
                            'prompts': (
                                plan.request.prompts[0].model_copy(
                                    update={'event_id': event.id},
                                ),
                            ),
                        },
                    )
                    execution = await self.transcript.start(
                        planned,
                        plan.origin.agent,
                        origin=plan.origin,
                        timeout_s=plan.timeout_s,
                        session=session,
                    )
                    execution_request = planned.model_copy(
                        update={'execution': execution},
                    )
            receipt = await self.view(
                session,
                event,
                principal,
                run=run if plan else None,
            )
            await self.finish(session, namespace, key, receipt)
        if execution_request is not None and lock is not None and run is not None:
            try:
                self.locks.add(lock)
                task = asyncio.create_task(
                    self.execute(execution_request, run, lock, principal.client),
                )
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            except BaseException:
                self.locks.discard(lock)
                await self.runs.finish(run, 'failed', 'Execution could not start')
                raise
        return receipt, False

    async def execute(
        self,
        request: TurnRequest,
        run: UUID,
        lock: RedisLock,
        client: ApiClient,
    ) -> None:
        reply = RunStreamReply(
            self.stream,
            run,
            request.channel,
            blobs=self.blobs,
            grant_owner=conversation_channel(client),
        )
        try:
            async with lock.renew():
                await self.turns.handle(request, reply)
        except asyncio.CancelledError:
            await asyncio.shield(self.runs.finish(run, 'failed', STOPPED))
            await reply.unfinished('cancelled')
            await reply.finish()
            raise
        except Exception:
            self.logger.exception('HTTP run failed')
            await self.runs.finish(run, 'failed', 'Execution failed')
            await reply.fail()
        finally:
            await reply.close()
            await lock.release()
            self.locks.discard(lock)

    async def dispose(self) -> None:
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    async def mutate(
        self,
        identifier: UUID,
        principal: EventPrincipal,
        operation: Literal['revision', 'retraction', 'reaction', 'cancellation'],
        body: Revision | None = None,
        *,
        emoji: str | None = None,
        label: str | None = None,
        key: str | None = None,
    ) -> tuple[EventReceipt, bool]:
        from app.contracts.channels import DECISION_DONE, ActionButton

        if operation != 'reaction' and (
            principal.run is not None or principal.client.asserted_user is not None
        ):
            raise MessageNotFoundError('Service ownership is required')
        namespace = self.namespace(principal, operation, str(identifier))
        fingerprint = self.fingerprint(
            {
                'body': body.model_dump(mode='json', exclude_unset=True)
                if body
                else None,
                'emoji': emoji,
                'label': label,
            },
        )
        replay = await self.replay(namespace, key, fingerprint)
        if replay is not None:
            return replay, True
        identity, _ = await self.author(principal)
        async with self.database.transaction() as session:
            replay = await self.reserve(session, namespace, key, fingerprint)
            if replay is not None:
                return replay, True
            delivery = DeliveryRepository(session, self.guid)
            target = identifier
            if operation == 'cancellation':
                target = await session.scalar(
                    select(EventRecord.id)
                    .where(
                        EventRecord.interaction_id == identifier,
                        EventRecord.kind == 'card',
                    )
                    .order_by(EventRecord.seq)
                    .limit(1),
                )
                if target is None:
                    raise MessageNotFoundError('Interaction not found')
            try:
                root = await delivery.root(target)
            except LookupError:
                raise MessageNotFoundError('Event not found') from None
            await self.history(session, principal.client)._record(
                root.conversation_id,
                lock=True,
            )
            if (
                principal.run is not None
                and principal.run.conversation_id != root.conversation_id
            ):
                raise MessageNotFoundError('Event not found')
            await self.check_attempt(session, principal)
            if root.kind not in ('message', 'card'):
                raise InvalidRequestError('Only messages and cards can be mutated')
            events = EventRepository(session, self.guid, self.clock)
            status = 'unchanged'
            event = Event.model_validate(root)
            if operation == 'reaction':
                channel, _ = await events.target(root.conversation_id)
                from app.features.channels.config import CHANNELS

                configured = (
                    self.config.section(CHANNELS).root.get(channel)
                    if CHANNELS.key in self.config.sections
                    else None
                )
                if configured is None or configured.kind != 'telegram':
                    raise InvalidRequestError(
                        'Target transport does not support reactions',
                    )
                actor = str(
                    identity.get('account_id')
                    or identity.get('actor_external_id')
                    or principal.identity,
                )
                previous = await session.scalar(
                    select(EventRecord)
                    .where(
                        EventRecord.target_id == root.id,
                        EventRecord.kind == 'reaction',
                        EventRecord.body['reaction_actor'].as_string() == actor,
                    )
                    .order_by(EventRecord.seq.desc())
                    .limit(1),
                )
                if (
                    previous is not None
                    and isinstance(previous.body, dict)
                    and previous.body.get('emoji') == emoji
                ):
                    event = Event.model_validate(previous)
                elif previous is not None or emoji is not None:
                    event = (
                        await events.append(
                            root.conversation_id,
                            [
                                EventDraft.model_validate_json(
                                    json.dumps(
                                        {
                                            **identity,
                                            'kind': 'reaction',
                                            'target_id': str(root.id),
                                            'agent_run_id': str(principal.run.id)
                                            if principal.run
                                            else None,
                                            'body': {
                                                'emoji': emoji,
                                                'reaction_actor': actor,
                                                'delivery': {'enabled': True},
                                            },
                                        },
                                    ),
                                ),
                            ],
                        )
                    )[0]
                    status = 'updated'
            else:
                try:
                    owned = await EventOwnershipRepository(
                        session,
                        self.guid,
                        self.clock.now(),
                    ).find(principal.client.key, root.id)
                except BlockingIOError:
                    raise MessageMutationBusyError(
                        'A mutation of this event is already pending',
                        headers={'Retry-After': '1'},
                    ) from None
                if owned is None:
                    raise MessageNotFoundError('Event not found')
                content = dict(owned.content) if isinstance(owned.content, dict) else {}
                if (
                    isinstance(content.get('agent'), str)
                    and content['agent'] not in principal.client.agents
                ):
                    raise MessageNotFoundError('Event not found')
                snapshot = owned.snapshot()
                expiry = content.get('expires_in_s')
                expiry = expiry if isinstance(expiry, int) else 86400
                interactions = InteractionRepository(session, self.guid, self.anchors)
                current = (
                    await interactions.get(owned.interaction_id)
                    if owned.interaction_id
                    else None
                )
                options = MessageOptions()
                actions_only = False
                labels = dict[str, JsonValue]()
                controller = False
                changed = False
                text = ''
                if operation == 'revision':
                    if body is None or owned.deleted:
                        raise InvalidRequestError('Event cannot be revised')
                    merged = content | body.model_dump(mode='json', exclude_unset=True)
                    updated = PushMessageRequest.model_validate(merged)
                    text = updated.text
                    changed = any(
                        content.get(name) != value
                        for name, value in body.model_dump(
                            mode='json',
                            exclude_unset=True,
                        ).items()
                    )
                    if changed:
                        snapshot['content'] = merged
                        options = MessageOptions(
                            blocks=updated.blocks,
                            actions=updated.actions,
                            urgency=updated.urgency,
                            sensitive=updated.sensitive,
                        )
                        if 'actions' in body.model_fields_set and merged.get(
                            'actions',
                        ) != content.get('actions'):
                            if current is not None:
                                await interactions.cancel_one(
                                    current.id,
                                    self.clock.now(),
                                    queue_actions=False,
                                )
                            choices = tuple(
                                Choice(label=action.label, value=action.value)
                                for action in updated.actions
                                if action.kind == 'decision'
                            )
                            current = None
                            if choices:
                                spec = InteractionSpec(
                                    kind='options',
                                    prompt=updated.text,
                                    choices=choices,
                                    links=tuple(
                                        action
                                        for action in updated.actions
                                        if action.kind == 'link'
                                    ),
                                    agent=updated.agent,
                                    context=updated.context,
                                    free_text=False,
                                    chat_turn=True,
                                )
                                current, _ = await interactions.create(
                                    owned.channel,
                                    owned.chat,
                                    spec,
                                    self.clock.now(),
                                    self.clock.now() + timedelta(seconds=expiry),
                                    target=root.id,
                                    conversation_id=root.conversation_id,
                                )
                            snapshot.update(
                                {
                                    'interaction_id': str(current.id)
                                    if current
                                    else None,
                                    'interaction_ids': [
                                        *(str(item) for item in owned.interaction_ids),
                                        *([str(current.id)] if current else []),
                                    ],
                                    'closed_label': None,
                                    'closed_label_code': None,
                                },
                            )
                            controller = True
                        elif current is not None:
                            await interactions.amend_prompt(
                                current.id,
                                updated.text,
                                self.clock.now(),
                            )
                            if current.response is not None:
                                answer = (
                                    current.choices[current.response.index].label
                                    if current.response.index is not None
                                    else current.response.text or ''
                                )
                                options = options.model_copy(
                                    update={
                                        'actions': (
                                            ActionButton(
                                                label=f'✓ {answer}',
                                                kind='decision',
                                                value=DECISION_DONE,
                                            ),
                                            *current.links,
                                        ),
                                    },
                                )
                            elif (
                                current.status != 'pending'
                                or current.expires_at <= self.clock.now()
                                or owned.closed_label is not None
                                or owned.closed_label_code is not None
                            ):
                                code = owned.closed_label_code or (
                                    'label.expired'
                                    if current.status == 'expired'
                                    or current.expires_at <= self.clock.now()
                                    else 'label.cancelled'
                                )
                                options = options.model_copy(
                                    update={
                                        'actions': (
                                            ActionButton(
                                                label=owned.closed_label or '',
                                                kind='decision',
                                                value=DECISION_DONE,
                                            ),
                                            *current.links,
                                        ),
                                    },
                                )
                                labels = (
                                    dict[str, JsonValue]({'0': {'code': code}})
                                    if owned.closed_label is None
                                    else dict[str, JsonValue]()
                                )
                        if (
                            current is not None
                            and current.status == 'pending'
                            and current.expires_at > self.clock.now()
                        ):
                            options = options.model_copy(
                                update={
                                    'actions': tuple(
                                        ActionButton(
                                            label=choice.label,
                                            kind='decision',
                                            value=f'i:{current.id.hex}:{index}',
                                        )
                                        for index, choice in enumerate(current.choices)
                                    )
                                    + current.links,
                                },
                            )
                elif operation == 'retraction':
                    changed = not owned.deleted
                    if changed:
                        if current is not None:
                            await interactions.cancel_one(
                                current.id,
                                self.clock.now(),
                                queue_actions=False,
                            )
                        snapshot['deleted'] = True
                else:
                    interaction = await interactions.get(identifier)
                    if interaction.status in ('resolved', 'consumed', 'expired') or (
                        interaction.status == 'pending'
                        and interaction.expires_at <= self.clock.now()
                    ):
                        raise InteractionRefusedError(
                            'Interaction has already been answered or expired',
                        )
                    if identifier == owned.interaction_id and not owned.deleted:
                        changed = not (
                            interaction.status == 'cancelled'
                            and (
                                owned.closed_label is not None
                                or owned.closed_label_code is not None
                            )
                        )
                        if changed:
                            await interactions.cancel_one(
                                identifier,
                                self.clock.now(),
                                queue_actions=False,
                            )
                            snapshot.update(
                                {
                                    'closed_label': owned.closed_label or label,
                                    'closed_label_code': owned.closed_label_code
                                    or (
                                        'label.auto_handled'
                                        if owned.closed_label is None and label is None
                                        else None
                                    ),
                                },
                            )
                            options = MessageOptions(
                                actions=(
                                    ActionButton(
                                        label=owned.closed_label or label or '',
                                        kind='decision',
                                        value=DECISION_DONE,
                                    ),
                                    *interaction.links,
                                ),
                            )
                            if snapshot['closed_label_code']:
                                labels = dict[str, JsonValue](
                                    {'0': {'code': snapshot['closed_label_code']}},
                                )
                            actions_only = True
                if changed:
                    delivery_metadata = dict[str, JsonValue](
                        enabled=True,
                        options=options.model_dump(mode='json'),
                        controller_set=controller,
                        interaction=str(current.id) if current else None,
                        action_labels=labels,
                    )
                    event = (
                        await events.append(
                            root.conversation_id,
                            [
                                EventDraft(
                                    kind='retraction'
                                    if operation == 'retraction'
                                    else 'revision',
                                    author='service',
                                    api_key=principal.client.key,
                                    target_id=root.id,
                                    interaction_id=current.id if current else None,
                                    body=dict[str, JsonValue](
                                        text=text,
                                        owner=snapshot,
                                        actions_only=actions_only,
                                        delivery=delivery_metadata,
                                    ),
                                ),
                            ],
                        )
                    )[0]
                    status = {
                        'revision': 'updated',
                        'retraction': 'deleted',
                        'cancellation': 'cancelled',
                    }[operation]
                else:
                    latest = await session.scalar(
                        select(EventRecord)
                        .where(
                            EventRecord.target_id == root.id,
                            EventRecord.body['owner'].is_not(None),
                        )
                        .order_by(EventRecord.seq.desc())
                        .limit(1),
                    )
                    if latest is not None:
                        event = Event.model_validate(latest)
            receipt = await self.view(
                session,
                event,
                principal,
                operation,
                root.id,
                status,
            )
            receipt = await MessageReceipts(self.guid).refresh(
                session,
                receipt,
            )
            if not isinstance(receipt, EventReceipt):
                raise TypeError('Invalid event receipt')
            await self.finish(session, namespace, key, receipt)
        return receipt, status == 'unchanged'
