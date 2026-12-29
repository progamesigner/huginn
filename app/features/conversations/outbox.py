import asyncio
from collections.abc import Callable
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import (
    CommandPrivacyContract,
    InboundMessage,
    MessageOptions,
    ReplyArtifact,
)
from app.contracts.notices import Notice
from app.features.notices.providers import notice_body
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .events import EventDraft
from .repositories.bindings import bind_conversation
from .repositories.delivery import DeliveryRepository
from .repositories.events import EventRepository
from .repositories.repository import ConversationRepository
from .sources.sqlalchemy import EventRecord


class OutboxService:
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        privacy: Callable[[], CommandPrivacyContract | None] = lambda: None,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.privacy = privacy

    async def publish(
        self,
        channel: str,
        chat: str,
        text: str | Notice,
        options: MessageOptions | None = None,
        *,
        source: InboundMessage | None = None,
        artifact: ReplyArtifact | None = None,
        conversation_id: UUID | None = None,
        run_id: UUID | None = None,
        agent: str | None = None,
        first_seq: int | None = None,
        non_replay: bool = True,
        recipient: dict[str, JsonValue] | None = None,
        help_menu: dict[str, JsonValue] | None = None,
        thread_key: str = '',
    ) -> UUID:
        async with asyncio.timeout(10), self.database.transaction() as session:
            return await self.write(
                session,
                channel,
                chat,
                text,
                options,
                source=source,
                artifact=artifact,
                conversation_id=conversation_id,
                run_id=run_id,
                agent=agent,
                first_seq=first_seq,
                non_replay=non_replay,
                recipient=recipient,
                help_menu=help_menu,
                thread_key=thread_key,
            )

    async def write(
        self,
        session: AsyncSession,
        channel: str,
        chat: str,
        text: str | Notice,
        options: MessageOptions | None = None,
        *,
        source: InboundMessage | None = None,
        artifact: ReplyArtifact | None = None,
        conversation_id: UUID | None = None,
        run_id: UUID | None = None,
        agent: str | None = None,
        first_seq: int | None = None,
        non_replay: bool = True,
        recipient: dict[str, JsonValue] | None = None,
        help_menu: dict[str, JsonValue] | None = None,
        thread_key: str = '',
    ) -> UUID:
        """Queue the message in the caller's transaction."""
        repository = ConversationRepository(session, self.guid, self.clock)
        conversation = (
            await repository.for_segment(conversation_id)
            if conversation_id is not None
            else await repository.get_or_create(
                channel,
                chat,
                source.thread_key if source is not None else thread_key,
            )
        )
        if conversation is None:
            raise LookupError('Conversation not found')
        if conversation.event_conversation_id is None:
            raise LookupError('Conversation not found')
        reply_to = None
        mappings = DeliveryRepository(session, self.guid)
        if source is not None:
            existing = await mappings.lookup(channel, chat, source.id)
            if existing is None:
                privacy = self.privacy()
                sensitive = (
                    (
                        privacy.sensitive_input(source.text)
                        or (
                            source.command is not None
                            and privacy.sensitive_input('/' + source.command.name)
                        )
                    )
                    if privacy
                    else source.command is not None
                    or source.text.lstrip().startswith('/')
                )
                inbound = (
                    await repository.events.append(
                        conversation.event_conversation_id,
                        [
                            EventDraft(
                                author='user',
                                actor_external_id=source.user or f'{channel}:{chat}',
                                body={
                                    'text': '[redacted]' if sensitive else source.text,
                                    'non_replay': True,
                                    'sensitive': sensitive,
                                },
                            ),
                        ],
                    )
                )[0]
                existing = await mappings.received(inbound.id, source.id)
            parent = await session.get(EventRecord, existing.event_id)
            if parent and parent.conversation_id == conversation.event_conversation_id:
                reply_to = parent.id
        target = (
            await session.scalar(
                select(EventRecord.id).where(
                    EventRecord.conversation_id == conversation.event_conversation_id,
                    EventRecord.seq == first_seq,
                ),
            )
            if first_seq is not None
            else None
        )
        body = dict[str, JsonValue](
            {
                **(notice_body(text) if isinstance(text, Notice) else {'text': text}),
                'non_replay': non_replay,
                'delivery': {
                    'enabled': True,
                    **(
                        {'bot_channel': source.bot_channel}
                        if source and source.bot_channel
                        else {}
                    ),
                    **({'help': help_menu} if help_menu is not None else {}),
                    'recipient': recipient
                    or (
                        {
                            'external_user_id': source.user,
                            'language_code': source.language_code,
                        }
                        if source
                        else {}
                    ),
                    'options': (
                        options
                        or MessageOptions(
                            urgency='silent' if isinstance(text, Notice) else 'normal',
                        )
                    ).model_dump(
                        mode='json',
                    ),
                },
            },
        )
        blobs = ()
        if artifact is not None:
            body.pop('text', None)
            body.update(notice_body(Notice(code='artifact')))
            body.update(
                {
                    'media_kind': artifact.kind,
                    'mime': artifact.mime,
                    'size': artifact.size,
                    'name': artifact.name,
                },
            )
            blobs = (UUID(artifact.blob),)
        event = (
            await repository.events.append(
                conversation.event_conversation_id,
                [
                    EventDraft(
                        kind='notice'
                        if isinstance(text, Notice) and artifact is None
                        else 'message',
                        author='system' if isinstance(text, Notice) else 'agent',
                        agent=None if isinstance(text, Notice) else agent or 'unknown',
                        agent_run_id=run_id,
                        target_id=target,
                        reply_to_id=reply_to,
                        body=body,
                        blob_ids=blobs,
                    ),
                ],
            )
        )[0]
        return event.id

    async def mutate(
        self,
        channel: str,
        chat: str,
        external: str,
        kind: str,
        *,
        text: str = '',
        options: MessageOptions | None = None,
        emoji: str = '',
        actions_only: bool = False,
    ) -> UUID:
        async with asyncio.timeout(10), self.database.transaction() as session:
            target = await self.target(session, channel, chat, external)
            return await self.revise(
                session,
                target,
                kind,
                text=text,
                options=options,
                emoji=emoji,
                actions_only=actions_only,
            )

    async def target(
        self,
        session: AsyncSession,
        channel: str,
        chat: str,
        reference: str,
    ) -> UUID:
        repository = DeliveryRepository(session, self.guid)
        if reference.startswith('event:'):
            root = await repository.root(UUID(reference.removeprefix('event:')))
            destination = await EventRepository(session, self.guid, self.clock).target(
                root.conversation_id,
            )
            if destination != (channel, chat):
                raise LookupError('Message mapping not found')
            return root.id
        mapping = await repository.lookup(channel, chat, reference)
        if mapping is None:
            raise LookupError('Message mapping not found')
        return mapping.event_id

    async def revise(
        self,
        session: AsyncSession,
        target: UUID,
        kind: str = 'revision',
        *,
        text: str = '',
        options: MessageOptions | None = None,
        emoji: str = '',
        actions_only: bool = False,
        controller_set: bool = False,
        interaction: UUID | None = None,
        action_labels: dict[str, JsonValue] | None = None,
    ) -> UUID:
        root = await DeliveryRepository(session, self.guid).root(target)
        events = EventRepository(session, self.guid, self.clock)
        from .sources.sqlalchemy import EventConversationRecord

        segment = await session.get(EventConversationRecord, root.conversation_id)
        if segment is None:
            raise LookupError('Conversation not found')
        await bind_conversation(
            session,
            self.guid,
            segment.chat_id,
            self.clock.now(),
            conversation_id=segment.id,
        )
        event = (
            await events.append(
                segment.id,
                [
                    EventDraft(
                        kind=kind,
                        author='system',
                        target_id=root.id,
                        body={
                            'text': text,
                            'emoji': emoji,
                            'actions_only': actions_only,
                            'non_replay': True,
                            'delivery': {
                                'action_labels': action_labels or {},
                                'controller_set': controller_set,
                                'interaction': str(interaction)
                                if interaction
                                else None,
                                'options': (options or MessageOptions()).model_dump(
                                    mode='json',
                                ),
                            },
                        },
                    ),
                ],
            )
        )[0]
        return event.id
