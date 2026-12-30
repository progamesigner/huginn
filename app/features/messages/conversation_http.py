from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID

from sqlalchemy import delete, exists, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.contracts.auth import ApiClient
from app.contracts.channels import CommandPrivacyContract
from app.core.channels import conversation_channel
from app.core.config.registry import HuginnConfig
from app.core.cursors import Cursor
from app.core.exceptions import (
    ForbiddenAgentError,
    ForbiddenTargetError,
    InvalidRequestError,
)
from app.core.schema import Collection
from app.core.targets import Target, TargetScope
from app.features.agents.config import AGENTS
from app.features.channels.config import CHANNELS
from app.features.channels.providers import verified_group_agents
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.conversations.exceptions import ConversationNotFoundError
from app.features.conversations.providers import (
    ConversationRecord,
    Event,
    EventBlobRecord,
    EventConversationRecord,
    EventRecord,
    EventRepository,
    HTTPGroupMemberRecord,
    bind_conversation,
    lock_chats,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.providers import InteractionRecord, InteractionRepository
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .conversation_schemas import ConversationView, EventView, TargetRequest, event_view


def group_channel(identifier: UUID) -> str:
    return f'http:group:{identifier}'


def allowed_agents(client: ApiClient, roster: list[str] | None) -> frozenset[str]:
    return client.agents if roster is None else client.agents.intersection(roster)


def validate_group_agents(config: HuginnConfig, names: Sequence[str]) -> None:
    agents = config.section(AGENTS).root
    for name in names:
        agent = agents.get(name)
        if (
            agent is None
            or agent.tools
            or agent.mcp
            or agent.hooks
            or agent.assets
            or any(not isinstance(entry, str) for entry in agent.use or ())
        ):
            raise ForbiddenAgentError(
                'Group replies require a model agent without tools',
            )


def public_message(event: Event, client: ApiClient) -> bool:
    body = event.body if isinstance(event.body, dict) else {}
    return (
        event.kind == 'message'
        and (
            event.author == 'user'
            or (event.author == 'agent' and event.agent in client.agents)
        )
        and body.get('sensitive') is not True
        and body.get('non_replay') is not True
    )


class ConversationHTTP:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        client: ApiClient,
        anchors: InteractionAnchorServiceContract,
        identities: IdentityResolutionServiceContract | None = None,
        privacy: CommandPrivacyContract | None = None,
    ) -> None:
        self.session, self.guid, self.clock = session, guid, clock
        self.config, self.client, self.anchors = config, client, anchors
        self.identities = identities
        self.privacy = privacy
        self.roster = None

    async def check_group(self, channel: str, chat: str) -> frozenset[str] | None:
        channels = (
            self.config.section(CHANNELS).root
            if CHANNELS.key in self.config.sections
            else {}
        )
        configured = channels.get(channel)
        bound = self.client.messages
        if not (bound and bound.group_members):
            if configured and configured.dynamic_groups and chat.startswith('-'):
                raise ForbiddenTargetError('Group access denied')
            return None
        user = dict(bound.group_members).get(self.client.asserted_user or '')
        if not user or (channel, chat) != (bound.channel, bound.chat):
            raise ForbiddenTargetError('Group access denied')
        enrolled = await verified_group_agents(
            self.session,
            self.config,
            channel,
            chat,
            user,
        )
        self.roster = enrolled & self.client.agents
        if not self.roster:
            raise ForbiddenTargetError('Group access denied')
        return self.roster

    def scope(self) -> TargetScope:
        channels = (
            frozenset(self.config.section(CHANNELS).root)
            if CHANNELS.key in self.config.sections
            else frozenset()
        )
        return TargetScope(self.client, channels)

    def target(self, channel: str | None = None, chat: str | None = None) -> Target:
        target = self.scope().target(channel, chat)
        if target.public_channel != 'http' and target.chat is None:
            raise InvalidRequestError('External target requires chat')
        return target

    def cursor(self, resource: str, **filters: str | None) -> Cursor:
        return Cursor(
            resource,
            {'key': self.client.key, 'user': self.client.asserted_user, **filters},
        )

    async def create_group(self, agents: list[str] | None = None) -> ConversationView:
        if self.client.messages is not None or self.client.asserted_user is None:
            raise ForbiddenTargetError('Group creation requires an unbound user')
        if agents is not None:
            self._validate_roster(agents)
        identifier = self.guid.generate()
        chat_id = await self.anchors.prepare(
            self.session,
            group_channel(identifier),
            str(identifier),
        )
        segment = EventConversationRecord(
            id=identifier,
            group_agents=agents,
            chat_id=chat_id,
            thread_key='',
            started_at=self.clock.now(),
        )
        self.session.add(segment)
        await self.session.flush()
        self.session.add(
            HTTPGroupMemberRecord(
                id=self.guid.generate(),
                conversation_id=identifier,
                member=conversation_channel(self.client),
                owner=True,
            ),
        )
        await self.session.flush()
        return await self.get(identifier)

    async def member(self, identifier: UUID, *, owner: bool = False) -> UUID:
        if self.client.messages is None and self.client.asserted_user is not None:
            query = select(HTTPGroupMemberRecord.id).where(
                HTTPGroupMemberRecord.conversation_id == identifier,
                HTTPGroupMemberRecord.member == conversation_channel(self.client),
            )
            if owner:
                query = query.where(HTTPGroupMemberRecord.owner)
            member = await self.session.scalar(query)
            if member is not None:
                return member
        raise ConversationNotFoundError('Conversation not found')

    def _validate_roster(self, agents: list[str]) -> None:
        if not set(agents) <= self.client.agents:
            raise ForbiddenAgentError('Choose allowed group agents')
        validate_group_agents(self.config, agents)

    async def agents(self, identifier: UUID) -> list[str]:
        segment, chat = await self._record(identifier)
        if self.roster is not None:
            return sorted(self.roster)
        if chat.channel != group_channel(identifier):
            raise ConversationNotFoundError('Conversation not found')
        return sorted(allowed_agents(self.client, segment.group_agents))

    async def set_agents(self, identifier: UUID, agents: list[str]) -> list[str]:
        segment, chat = await self._record(identifier, lock=True, owner=True)
        if chat.channel != group_channel(identifier):
            raise ConversationNotFoundError('Conversation not found')
        if segment.ended_at is not None:
            raise InvalidRequestError('Conversation is closed')
        self._validate_roster(agents)
        segment.group_agents = agents
        await self.session.flush()
        return sorted(agents)

    async def set_member(
        self,
        identifier: UUID,
        user: str,
        *,
        present: bool,
    ) -> ConversationView:
        segment, chat = await self._record(identifier, lock=True, owner=True)
        if chat.channel != group_channel(identifier):
            raise ConversationNotFoundError('Conversation not found')
        if not user.strip() or user == self.client.asserted_user:
            raise InvalidRequestError('Choose another user')
        member = conversation_channel(replace(self.client, asserted_user=user))
        if present:
            if segment.ended_at is not None:
                raise InvalidRequestError('Conversation is closed')
            await self.session.execute(
                insert(HTTPGroupMemberRecord)
                .values(
                    id=self.guid.generate(),
                    conversation_id=identifier,
                    member=member,
                    owner=False,
                )
                .on_conflict_do_nothing(index_elements=['conversation_id', 'member']),
            )
        else:
            await self.session.execute(
                delete(HTTPGroupMemberRecord).where(
                    HTTPGroupMemberRecord.conversation_id == identifier,
                    HTTPGroupMemberRecord.member == member,
                    HTTPGroupMemberRecord.owner.is_(False),
                ),
            )
        return await self.view(segment, chat)

    async def _record(
        self,
        identifier: UUID,
        *,
        lock: bool = False,
        owner: bool = False,
    ) -> tuple[EventConversationRecord, ConversationRecord]:
        row = (
            await self.session.execute(
                select(EventConversationRecord, ConversationRecord)
                .join(
                    ConversationRecord,
                    EventConversationRecord.chat_id == ConversationRecord.id,
                )
                .where(EventConversationRecord.id == identifier),
            )
        ).one_or_none()
        if row is None:
            raise ConversationNotFoundError('Conversation not found')
        segment, chat = row
        group = chat.channel == group_channel(identifier)
        if group:
            await self.member(identifier, owner=owner)
        else:
            self.scope().resource(
                chat.channel,
                chat.chat_id,
                segment.agent,
                not_found=ConversationNotFoundError,
            )
            if await self.check_group(chat.channel, chat.chat_id) is not None and owner:
                raise ForbiddenTargetError('Telegram manages this group')
        if lock:
            await lock_chats(self.session, [chat.id])
            segment = await self.session.scalar(
                select(EventConversationRecord)
                .where(EventConversationRecord.id == identifier)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True),
            )
            if segment is None:
                raise ConversationNotFoundError('Conversation not found')
            if group:
                await self.member(identifier, owner=owner)
        return segment, chat

    async def view(
        self,
        segment: EventConversationRecord,
        chat: ConversationRecord,
    ) -> ConversationView:
        if self.roster is not None:
            return ConversationView(
                id=segment.id,
                target=TargetRequest(channel=chat.channel, chat=chat.chat_id),
                thread_key=segment.thread_key,
                agent=None,
                started_at=segment.started_at,
                ended_at=segment.ended_at,
                last_seq=segment.last_seq,
            )
        if chat.channel == group_channel(segment.id):
            return ConversationView(
                id=segment.id,
                target=TargetRequest(channel='http-group', chat=str(segment.id)),
                thread_key='',
                agent=None,
                started_at=segment.started_at,
                ended_at=segment.ended_at,
                last_seq=segment.last_seq,
            )
        public_channel = (
            self.target().public_channel
            if chat.channel == self.target().channel
            else chat.channel
        )
        retraction = aliased(EventRecord)
        latest = await self.session.scalar(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == segment.id,
                EventRecord.kind.in_(('message', 'card', 'answer')),
                EventRecord.body['non_replay'].as_boolean().is_not(True),
                ~exists(
                    select(retraction.id).where(
                        retraction.target_id == EventRecord.id,
                        retraction.kind == 'retraction',
                    ),
                ),
            )
            .order_by(EventRecord.seq.desc())
            .limit(1),
        )
        preview = None
        if latest is not None:
            event = Event.model_validate(latest)
            if event.id in await self._masked([event]):
                event = event.model_copy(update={'body': {'sensitive': True}})
            text = event_view(event, privacy=self.privacy).content.get('text')
            preview = text[:120] if isinstance(text, str) else None
        return ConversationView(
            id=segment.id,
            target=TargetRequest(channel=public_channel, chat=chat.chat_id),
            thread_key=segment.thread_key,
            agent=segment.agent,
            started_at=segment.started_at,
            ended_at=segment.ended_at,
            last_seq=segment.last_seq,
            preview=preview,
        )

    async def get(self, identifier: UUID) -> ConversationView:
        return await self.view(*await self._record(identifier))

    async def listing(
        self,
        channel: str | None,
        chat: str | None,
        limit: int,
        token: str | None,
    ) -> Collection[ConversationView]:
        target = self.target(channel, chat)
        if target.chat is not None:
            await self.check_group(target.channel, target.chat)
        cursor = self.cursor('conversations', channel=target.channel, chat=target.chat)
        query = (
            select(EventConversationRecord, ConversationRecord)
            .join(
                ConversationRecord,
                EventConversationRecord.chat_id == ConversationRecord.id,
            )
            .where(
                ConversationRecord.channel == target.channel,
                (
                    EventConversationRecord.agent.is_(None)
                    | EventConversationRecord.agent.in_(self.client.agents)
                ),
            )
        )
        if target.chat is not None:
            query = query.where(ConversationRecord.chat_id == target.chat)
        if token is not None:
            stamp, identifier = cursor.decode_time_uuid(token)
            query = query.where(
                tuple_(EventConversationRecord.started_at, EventConversationRecord.id)
                < (stamp, identifier),
            )
        rows = (
            await self.session.execute(
                query.order_by(
                    EventConversationRecord.started_at.desc(),
                    EventConversationRecord.id.desc(),
                ).limit(limit + 1),
            )
        ).all()
        page_rows = rows[:limit]
        data = await self._views(page_rows)
        return Collection(
            data=data,
            next_cursor=cursor.encode(
                [data[-1].started_at.isoformat(), str(data[-1].id)],
            )
            if len(rows) > limit
            else None,
        )

    async def _views(
        self,
        rows: Sequence[tuple[EventConversationRecord, ConversationRecord]],
    ) -> list[ConversationView]:
        if self.roster is not None:
            return [await self.view(segment, chat) for segment, chat in rows]
        if not rows:
            return []
        target_scope = self.target()
        retraction = aliased(EventRecord)
        ids = [segment.id for segment, _ in rows]
        latest_rows = list(
            await self.session.scalars(
                select(EventRecord)
                .distinct(EventRecord.conversation_id)
                .where(
                    EventRecord.conversation_id.in_(ids),
                    EventRecord.kind.in_(('message', 'card', 'answer')),
                    EventRecord.body['non_replay'].as_boolean().is_not(True),
                    ~exists(
                        select(retraction.id).where(
                            retraction.target_id == EventRecord.id,
                            retraction.kind == 'retraction',
                        ),
                    ),
                )
                .order_by(EventRecord.conversation_id, EventRecord.seq.desc()),
            ),
        )
        latest_events = {
            row.conversation_id: Event.model_validate(row) for row in latest_rows
        }
        masked = await self._masked(list(latest_events.values()))
        result = []
        for segment, chat in rows:
            public_channel = (
                target_scope.public_channel
                if chat.channel == target_scope.channel
                else chat.channel
            )
            preview = None
            event = latest_events.get(segment.id)
            if event is not None:
                if event.id in masked:
                    event = event.model_copy(update={'body': {'sensitive': True}})
                text = event_view(event, privacy=self.privacy).content.get('text')
                preview = text[:120] if isinstance(text, str) else None
            result.append(
                ConversationView(
                    id=segment.id,
                    target=TargetRequest(channel=public_channel, chat=chat.chat_id),
                    thread_key=segment.thread_key,
                    agent=segment.agent,
                    started_at=segment.started_at,
                    ended_at=segment.ended_at,
                    last_seq=segment.last_seq,
                    preview=preview,
                ),
            )
        return result

    async def events(
        self,
        identifier: UUID,
        limit: int,
        token: str | None = None,
        *,
        after: int = 0,
    ) -> Collection[EventView]:
        segment, chat = await self._record(identifier)
        cursor = self.cursor('conversation-events', conversation=str(identifier))
        if token is not None:
            value = cursor.decode(token)
            if type(value) is not int:
                raise InvalidRequestError('Invalid event cursor')
            after = value
        if not 0 <= after <= segment.last_seq:
            raise InvalidRequestError('Event cursor exceeds conversation sequence')
        if after == segment.last_seq:
            return Collection(data=[], next_cursor=None)
        if self.roster is not None or chat.channel == group_channel(identifier):
            rows = await self.session.scalars(
                select(EventRecord)
                .where(
                    EventRecord.conversation_id == identifier,
                    EventRecord.seq > after,
                    EventRecord.kind == 'message',
                    (EventRecord.author == 'user')
                    | (
                        (EventRecord.author == 'agent')
                        & EventRecord.agent.in_(self.roster or self.client.agents)
                    ),
                    EventRecord.body['sensitive'].as_boolean().is_not(True),
                    EventRecord.body['non_replay'].as_boolean().is_not(True),
                )
                .order_by(EventRecord.seq)
                .limit(limit + 1),
            )
            data = [
                event_view(Event.model_validate(row), privacy=self.privacy)
                for row in rows
            ]
            return Collection(
                data=data[:limit],
                next_cursor=cursor.encode(data[limit - 1].seq)
                if len(data) > limit
                else None,
            )
        events = await EventRepository(self.session, self.guid, self.clock).read(
            identifier,
            after,
            limit + 1,
        )
        page = events[:limit]
        if not page:
            return Collection(data=[], next_cursor=None)
        blobs = dict[UUID, list[UUID]]()
        for record in await self.session.scalars(
            select(EventBlobRecord)
            .where(EventBlobRecord.event_id.in_([event.id for event in page]))
            .order_by(EventBlobRecord.position),
        ):
            blobs.setdefault(record.event_id, []).append(record.blob_id)
        masked = await self._masked(page)
        data = [
            event_view(
                event.model_copy(update={'body': {'sensitive': True}})
                if event.id in masked
                else event,
                blobs.get(event.id),
                privacy=self.privacy,
            )
            for event in page
        ]
        return Collection(
            data=data,
            next_cursor=cursor.encode(data[-1].seq) if len(events) > limit else None,
        )

    async def _masked(self, events: list[Event]) -> set[UUID]:
        if not events:
            return set()
        known = {event.id: event for event in events}
        missing = {
            event.target_id for event in events if event.target_id is not None
        } - known.keys()
        while missing:
            rows = list(
                await self.session.scalars(
                    select(EventRecord).where(EventRecord.id.in_(missing)),
                ),
            )
            for row in rows:
                known[row.id] = Event.model_validate(row)
            missing = {
                row.target_id for row in rows if row.target_id is not None
            } - known.keys()
        answer_interactions = [
            event.interaction_id
            for event in events
            if event.kind == 'answer' and event.interaction_id is not None
        ]
        private_cards = (
            dict(
                (
                    await self.session.execute(
                        select(
                            InteractionRecord.id,
                            InteractionRecord.account_id,
                        ).where(
                            InteractionRecord.id.in_(answer_interactions),
                            InteractionRecord.account_id.is_not(None),
                        ),
                    )
                ).all(),
            )
            if answer_interactions
            else {}
        )
        account = None
        if (
            private_cards
            and self.client.asserted_user is not None
            and self.identities is not None
        ):
            principal = await self.identities.resolve(
                'http',
                self.client.key,
                self.client.asserted_user,
            )
            if isinstance(principal, LinkedPrincipal):
                account = principal.user_id
        masked = set[UUID]()
        for event in events:
            if (
                event.kind == 'answer'
                and event.interaction_id in private_cards
                and private_cards[event.interaction_id] != account
            ):
                masked.add(event.id)
            current, visited = event, set[UUID]()
            while current.id not in visited:
                visited.add(current.id)
                body = current.body if isinstance(current.body, dict) else {}
                if body.get('sensitive') is True:
                    masked.add(event.id)
                    break
                if current.target_id is None or current.target_id not in known:
                    break
                current = known[current.target_id]
        return masked

    async def _close(self, segment: EventConversationRecord) -> None:
        if segment.ended_at is not None:
            return
        interactions = list(
            await self.session.scalars(
                select(InteractionRecord.id)
                .where(
                    InteractionRecord.conversation_id == segment.id,
                    InteractionRecord.status == 'pending',
                )
                .order_by(InteractionRecord.id),
            ),
        )
        repository = InteractionRepository(self.session, self.guid, self.anchors)
        for identifier in interactions:
            await repository.cancel_one(identifier, self.clock.now())
        segment.ended_at = self.clock.now()
        await self.session.flush()

    async def close(self, identifier: UUID) -> ConversationView:
        segment, chat = await self._record(identifier, lock=True, owner=True)
        await self._close(segment)
        return await self.view(segment, chat)

    async def create(
        self,
        channel: str | None,
        chat_id: str | None,
        thread_key: str,
    ) -> ConversationView:
        target = self.target(channel, chat_id)
        if target.chat is None:
            raise InvalidRequestError('Target chat is required')
        if await self.check_group(target.channel, target.chat) is not None:
            raise ForbiddenTargetError('Telegram manages this group')
        chat_identifier = await self.anchors.prepare(
            self.session,
            target.channel,
            target.chat,
        )
        await lock_chats(self.session, [chat_identifier])
        prior = await self.session.scalar(
            select(EventConversationRecord)
            .where(
                EventConversationRecord.chat_id == chat_identifier,
                EventConversationRecord.thread_key == thread_key,
                EventConversationRecord.ended_at.is_(None),
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True),
        )
        if prior is not None:
            if prior.agent is not None and prior.agent not in self.client.agents:
                raise ConversationNotFoundError('Conversation not found')
            await self._close(prior)
        segment = await bind_conversation(
            self.session,
            self.guid,
            chat_identifier,
            self.clock.now(),
            thread_key=thread_key,
        )
        chat_record = await self.session.get(ConversationRecord, chat_identifier)
        if chat_record is None:
            raise ConversationNotFoundError('Conversation not found')
        return await self.view(segment, chat_record)
