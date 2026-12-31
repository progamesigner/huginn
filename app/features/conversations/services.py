from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ReplyArtifact
from app.contracts.notices import Notice
from app.contracts.runs import LocalRunsContract, RunOrigin
from app.core.config.registry import HuginnConfig
from app.core.history import (
    iso_timestamp,
    message_tag,
    open_tag,
    resolve_time_zone,
)
from app.core.localization import config_localization_defaults
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    load_instructions,
    resolve_agent_selection,
)
from app.features.agents.contracts import (
    RunGuidance,
    TranscriptServiceContract,
    current_guidance,
)
from app.features.agents.entities import (
    PromptAttachment,
    RoutingContext,
    RoutingHistory,
    RoutingTurn,
    TranscriptExecution,
    TranscriptOutput,
    TurnPrompt,
    TurnRequest,
)
from app.features.blobs.config import BLOBS, RetentionConfig
from app.features.blobs.contracts import BlobReferenceSource, BlobServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.llm import LLMContract, Message, ModelRef, ToolCallSegment, ToolResultSegment
from lib.observability import Logger
from lib.temporal import ClockContract

from .compaction import CompactionService, ConversationCompactor
from .config import COMPACTION
from .contracts import (
    ConversationAnchorServiceContract,
    ConversationServiceContract,
)
from .entities import Conversation, ConversationAnchor, Part, Turn
from .events import Event, EventDraft
from .outbox import OutboxService
from .rendering import author_name, render_events
from .repositories import ConversationRepository
from .repositories.anchors import AnchorRepository
from .repositories.bindings import bind_conversation, lock_chats
from .repositories.claims import check_claim
from .repositories.delivery import DeliveryRepository
from .sources.sqlalchemy import (
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from .tool_events import tool_drafts


def _compactor(
    database: DatabaseContract,
    guid: GUIDContract,
    clock: ClockContract,
    llm: LLMContract,
    config: HuginnConfig,
    agent: str,
    logger: Logger,
) -> ConversationCompactor:
    configured = config.section(AGENTS).root[agent]
    return ConversationCompactor(
        database,
        guid,
        clock,
        CompactionService(
            llm,
            instructions=load_instructions(configured),
            instruction=config.section(COMPACTION).summary_prompt,
            logger=logger,
        ),
    )


def routing_turn(turn: Turn) -> RoutingTurn:
    user = []
    answer = []
    attachments = []
    for part in turn.parts:
        text = part.payload.get('text')
        if part.role == 'user':
            if part.kind in ('text', 'audio') and isinstance(text, str):
                user.append(text)
            if part.kind in ('audio', 'document', 'image', 'video'):
                attachments.append(part.kind)
        elif part.role == 'assistant' and part.kind == 'text' and isinstance(text, str):
            answer.append(text)
    return RoutingTurn(
        agent=turn.agent,
        user=tuple(user),
        answer='\n'.join(answer),
        attachments=tuple(attachments),
    )


_TEXT = 'text'


def _placeholder(artifact: ReplyArtifact) -> str:
    return f'[generated {artifact.kind}: {artifact.name or artifact.mime}]'


# NOTE: the tool stored the bytes already; the part names the blob and nothing more
def _artifact(artifact: ReplyArtifact) -> Part:
    return Part(
        role='assistant',
        kind=artifact.kind,
        payload={
            'text': _placeholder(artifact),
            'blob': artifact.blob,
            'mime': artifact.mime,
            'size': artifact.size,
            'name': artifact.name,
        },
    )


def _draft(part: Part, **values: object) -> EventDraft:
    body = dict(part.payload)
    body.pop('actor', None)
    blobs = []
    attachments = list[JsonValue]()
    for purpose, key in (('original', 'blob'), ('extracted', 'extracted_blob')):
        value = body.pop(key, None)
        if isinstance(value, str):
            identifier = UUID(value)
            if identifier not in blobs:
                blobs.append(identifier)
            attachments.append(
                {'purpose': purpose, 'position': blobs.index(identifier)},
            )
    if attachments:
        body['attachments'] = attachments
    body['media_kind'] = part.kind
    return EventDraft.model_validate(dict(values, body=body, blob_ids=tuple(blobs)))


class ConversationTranscript:
    blobs: BlobServiceContract
    conversation: Conversation
    repository: ConversationRepository
    retention: RetentionConfig
    transaction: AsyncSession

    def __init__(
        self,
        transaction: AsyncSession,
        repository: ConversationRepository,
        blobs: BlobServiceContract,
        conversation: Conversation,
        retention: RetentionConfig,
    ) -> None:
        self.blobs = blobs
        self.conversation = conversation
        self.repository = repository
        self.retention = retention
        self.transaction = transaction

    async def history(self) -> tuple[Message, ...]:
        events = await self.repository.read_events(self.conversation)
        context = await self.repository.render_context(events)
        return tuple(item.message() for item in render_events(events, context))

    async def _media(self, attachment: PromptAttachment, actor: str) -> Part:
        blob = await self.blobs.store(
            self.transaction,
            attachment.mime,
            attachment.data,
            kind=attachment.kind,
            filename=attachment.name,
            ttl=self.retention.inbound,
        )
        extracted_blob = None
        if attachment.document_text is not None:
            extracted = await self.blobs.store(
                self.transaction,
                'text/markdown',
                attachment.document_text.encode(),
                kind='document',
                filename=attachment.name,
                ttl=self.retention.generated,
            )
            extracted_blob = str(extracted.id)

        return Part(
            role='user',
            kind=attachment.kind,
            payload={
                'text': attachment.transcript or attachment.hint,
                'actor': actor,
                'blob': str(blob.id),
                'sha256': blob.sha256,
                'mime': blob.mime,
                'size': blob.size,
                'reference': attachment.reference,
                'unique': attachment.unique,
                'extracted_blob': extracted_blob,
            },
        )


class ConversationControl(ConversationServiceContract):
    logger: Logger
    clock: ClockContract
    config: HuginnConfig
    database: DatabaseContract
    guid: GUIDContract
    llm: LLMContract

    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        llm: LLMContract,
        config: HuginnConfig,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='conversations')
        self.clock = clock
        self.config = config
        self.database = database
        self.guid = guid
        self.llm = llm

    @override
    async def compact(self, channel: str, chat: str, thread_key: str = '') -> bool:
        async with self.database.session() as session:
            repository = ConversationRepository(session, self.guid, self.clock)
            conversation = await repository.find_by_chat(channel, chat, thread_key)
            if conversation is None:
                return False
            agent = await repository.latest_agent(conversation)
        if agent is None or agent not in self.config.section(AGENTS).root:
            self.logger.warning(
                'Conversation %s has no configured latest agent %r',
                conversation.id,
                agent,
            )
            return False
        ref = resolve_agent_selection(
            self.config.section(AGENTS).root[agent],
            self.config.section(DEFAULTS),
        )
        result = await _compactor(
            self.database,
            self.guid,
            self.clock,
            self.llm,
            self.config,
            agent,
            self.logger,
        ).prepare(conversation, ref, force=True)
        return result.compacted

    @override
    async def prepare(
        self,
        channel: str,
        chat: str,
        agent: str,
        thread_key: str = '',
    ) -> None:
        try:
            async with self.database.session() as session:
                conversation = await ConversationRepository(
                    session,
                    self.guid,
                    self.clock,
                ).find_by_chat(channel, chat, thread_key)
            if conversation is not None:
                ref = resolve_agent_selection(
                    self.config.section(AGENTS).root[agent],
                    self.config.section(DEFAULTS),
                )
                await _compactor(
                    self.database,
                    self.guid,
                    self.clock,
                    self.llm,
                    self.config,
                    agent,
                    self.logger,
                ).prepare(conversation, ref)
        except Exception:
            self.logger.exception('Could not compact scheduled conversation %s', chat)

    @override
    async def reset(self, channel: str, chat: str, thread_key: str = '') -> bool:
        async with self.database.transaction() as session:
            repository = ConversationRepository(session, self.guid, self.clock)
            conversation = await repository.find_by_chat(channel, chat, thread_key)
            if conversation is None:
                return False
            # NOTE: another topic's compaction moves the chat's version, so read it locked
            await lock_chats(session, [conversation.id])
            conversation = await repository.find_by_chat(channel, chat, thread_key)
            if conversation is None:
                return False
            reset = await repository.reset(conversation, conversation.compact_version)
            if isinstance(guidance := current_guidance(), RunGuidance):
                await check_claim(session, guidance.claim, 'write')

        return reset is not None


class ConversationTranscriptStore(TranscriptServiceContract):
    logger: Logger
    blobs: BlobServiceContract
    clock: ClockContract
    config: HuginnConfig
    database: DatabaseContract
    guid: GUIDContract
    llm: LLMContract

    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        llm: LLMContract,
        config: HuginnConfig,
        blobs: BlobServiceContract,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='conversations')
        self.blobs = blobs
        self.clock = clock
        self.config = config
        self.database = database
        self.guid = guid
        self.llm = llm

    @override
    async def history(
        self,
        channel: str,
        chat: str,
    ) -> tuple[Message, ...]:
        async with self._open(channel, chat) as transcript:
            return await transcript.history()

    @override
    async def routing_samples(
        self,
        channel: str,
        since: datetime,
        history_turns: int,
    ) -> AsyncIterator[RoutingHistory]:
        async with self.database.session() as session:
            repository = self._repository(session)
            async for turn, preceding in repository.routing_samples(
                channel,
                since,
                history_turns,
            ):
                current = routing_turn(turn)
                prompts = tuple(
                    TurnPrompt(text=text, actor='') for text in current.user
                )
                if current.attachments:
                    prompts += (
                        TurnPrompt(
                            text='[attachments: '
                            + '; '.join(current.attachments)
                            + ']',
                            actor='',
                        ),
                    )
                # NOTE: a slow reader must not hold the page's transaction open
                await session.commit()
                # NOTE: a summary is rewritten in place, so today's says nothing about
                # what the router saw back then
                yield RoutingHistory(
                    id=str(turn.id),
                    historical_agent=turn.agent,
                    context=RoutingContext(
                        current=prompts,
                        turns=tuple(routing_turn(prior) for prior in preceding),
                    ),
                    created_at=turn.created_at,
                    previous_at=preceding[-1].created_at if preceding else None,
                )

    @override
    async def recent_turns(
        self,
        channel: str,
        chat: str,
        limit: int,
        *,
        conversation_id: UUID | None = None,
        thread_key: str = '',
    ) -> tuple[tuple[RoutingTurn, ...], str | None]:
        if limit <= 0:
            return (), None
        async with self.database.session() as session:
            repository = self._repository(session)
            conversation = (
                await repository.for_segment(conversation_id)
                if conversation_id is not None
                else await repository.find_by_chat(channel, chat, thread_key)
            )
            if conversation is None:
                return (), None
            turns = await repository.load_routing_turns(conversation, limit)
            payload = await repository.load_current_summary(conversation)
            summary = payload.get('summary') if payload else None
        return tuple(routing_turn(turn) for turn in turns), (
            summary if isinstance(summary, str) else None
        )

    @override
    async def document_blobs(self, channel: str, chat: str) -> frozenset[str]:
        async with self.database.transaction() as session:
            repository = self._repository(session)
            conversation = await repository.find_by_chat(channel, chat)
            if conversation is None:
                return frozenset()
            return await repository.load_document_blob_ids(conversation)

    async def _prepare_start(
        self,
        session: AsyncSession,
        request: TurnRequest,
        origin: RunOrigin,
    ) -> tuple[
        ConversationRepository,
        Conversation,
        EventConversationRecord,
        dict[UUID, Event],
    ]:
        if request.channel == 'job' and request.parent is not None:
            # Stop takes the parent chat before the job's private chat.
            parent = await session.scalar(
                text('SELECT chat_id FROM agent_run WHERE id = :id'),
                {'id': request.parent.run},
            )
            if parent is not None:
                await lock_chats(session, [parent])
        repository = self._repository(session)
        chat = await repository.get_or_create(
            request.channel,
            request.chat,
            request.thread_key,
        )
        identifiers = tuple(
            dict.fromkeys(
                prompt.interaction_id
                for prompt in request.prompts
                if prompt.interaction_id is not None
            ),
        )
        bound = request.conversation_id
        for identifier in identifiers:
            owner = await session.scalar(
                text('SELECT conversation_id FROM interaction WHERE id = :id'),
                {'id': identifier},
            )
            if owner is None or (bound is not None and bound != owner):
                raise ValueError('Batch inputs must belong to the same conversation')
            bound = owner
        if request.parent is not None:
            previous = await session.scalar(
                text(
                    'SELECT conversation_id FROM agent_run WHERE parent_run_id = :parent AND chat_id = :chat ORDER BY created_at, id LIMIT 1',
                ),
                {'parent': request.parent.run, 'chat': chat.id},
            )
            if previous is not None:
                bound = previous
        segment = await bind_conversation(
            session,
            self.guid,
            chat.id,
            self.clock.now(),
            conversation_id=bound,
            parent_run_id=(request.run_id or origin.run_id)
            if bound is None
            and not any(p.update_id is not None for p in request.prompts)
            else None,
            thread_key=request.thread_key,
        )
        inputs = {}
        if identifiers:
            for row in await session.scalars(
                select(EventRecord)
                .where(
                    EventRecord.kind == 'answer',
                    EventRecord.interaction_id.in_(identifiers),
                )
                .order_by(EventRecord.seq),
            ):
                if row.interaction_id is not None:
                    inputs.setdefault(row.interaction_id, Event.model_validate(row))
        logical = request.parent.run if request.parent else request.run_id
        if logical is not None and any(
            prompt.source is not None for prompt in request.prompts
        ):
            parents = (
                [logical]
                if request.parent is None
                else list(
                    await session.scalars(
                        text(
                            'SELECT id FROM agent_run WHERE parent_run_id = :parent AND chat_id = :chat',
                        ),
                        {'parent': logical, 'chat': chat.id},
                    ),
                )
            )
            previous = await session.scalar(
                select(EventRecord)
                .where(
                    EventRecord.kind == 'trigger',
                    EventRecord.conversation_id == segment.id,
                    EventRecord.agent_run_id.in_(parents),
                )
                .order_by(EventRecord.seq)
                .limit(1),
            )
            if previous is not None:
                inputs[logical] = Event.model_validate(previous)
        if request.input_events:
            rows = list(
                await session.scalars(
                    select(EventRecord).where(
                        EventRecord.id.in_(request.input_events),
                        EventRecord.conversation_id == segment.id,
                        EventRecord.agent_run_id == request.run_id,
                    ),
                ),
            )
            if len(rows) != len(request.input_events):
                raise ValueError(
                    'Input events must belong to this run and conversation',
                )
            inputs.update({row.id: Event.model_validate(row) for row in rows})
        return repository, chat, segment, inputs

    def _start_snapshot(
        self,
        chat: Conversation,
        segment: EventConversationRecord,
        inputs: Mapping[UUID, Event],
    ) -> Conversation:
        return chat.model_copy(
            update={
                'event_conversation_id': segment.id,
                'cutoff_seq': min(
                    (answer.seq for answer in inputs.values()),
                    default=segment.last_seq + 1,
                ),
            },
        )

    @override
    async def start(
        self,
        request: TurnRequest,
        agent: str,
        *,
        origin: RunOrigin,
        timeout_s: int,
        runs: LocalRunsContract | None = None,
        session: AsyncSession | None = None,
        route: Callable[[RoutingContext], Awaitable[tuple[RunOrigin, int]]]
        | None = None,
    ) -> TranscriptExecution:
        if session is not None:
            if route is not None:
                raise ValueError('Routing must finish before transaction acceptance')
            prepared = await self._prepare_start(session, request, origin)
            return await self._start_locked(
                session,
                request,
                origin,
                timeout_s,
                runs,
                *prepared,
            )
        # Admission bound these updates. A fixed agent needs no history or prior input checks.
        if (
            route is not None
            and request.policy.agent is not None
            and request.claim is not None
            and request.parent is None
            and request.conversation_id is None
            and not request.input_events
            and request.prompts
            and all(
                prompt.update_id is not None
                and prompt.event_id is None
                and prompt.interaction_id is None
                and prompt.source is None
                for prompt in request.prompts
            )
        ):
            origin, timeout_s = await route(RoutingContext(current=request.prompts))
            route = None
        if route is None:
            async with self.database.transaction() as transaction:
                prepared = await self._prepare_start(transaction, request, origin)
                return await self._start_locked(
                    transaction,
                    request,
                    origin,
                    timeout_s,
                    runs,
                    *prepared,
                )
        while True:
            async with self.database.transaction() as transaction:
                repository, chat, segment, inputs = await self._prepare_start(
                    transaction,
                    request,
                    origin,
                )
                snapshot = self._start_snapshot(chat, segment, inputs)
                version = (segment.id, segment.last_seq)
                selection = request.policy.selection
                turns, summary = (), None
                if (
                    request.policy.agent is None
                    and selection is not None
                    and selection.history_limit
                ):
                    turns = tuple(
                        routing_turn(turn)
                        for turn in await repository.load_routing_turns(
                            snapshot,
                            selection.history_limit,
                        )
                    )
                    payload = await repository.load_current_summary(snapshot)
                    summary = payload.get('summary') if payload else None
                context = RoutingContext(
                    current=request.prompts,
                    turns=turns,
                    summary=summary if isinstance(summary, str) else None,
                )
            origin, timeout_s = await route(context)
            async with self.database.transaction() as transaction:
                prepared = await self._prepare_start(transaction, request, origin)
                if (prepared[2].id, prepared[2].last_seq) != version:
                    continue
                return await self._start_locked(
                    transaction,
                    request,
                    origin,
                    timeout_s,
                    runs,
                    *prepared,
                )

    async def _start_locked(
        self,
        session: AsyncSession,
        request: TurnRequest,
        origin: RunOrigin,
        timeout_s: int,
        runs: LocalRunsContract | None,
        repository: ConversationRepository,
        chat: Conversation,
        segment: EventConversationRecord,
        inputs: Mapping[UUID, Event],
    ) -> TranscriptExecution:
        interaction_ids = tuple(
            dict.fromkeys(
                prompt.interaction_id
                for prompt in request.prompts
                if prompt.interaction_id is not None
            ),
        )
        for identifier in interaction_ids:
            state = await session.scalar(
                text('SELECT status FROM interaction WHERE id = :id FOR NO KEY UPDATE'),
                {'id': identifier},
            )
            if state == 'resolved':
                await session.execute(
                    text(
                        "UPDATE interaction SET status = 'consumed', consumed_at = :now, updated_at = :now WHERE id = :id",
                    ),
                    {'id': identifier, 'now': self.clock.now()},
                )
                await session.execute(
                    text("SELECT pg_notify('huginn_interactions', :id)"),
                    {'id': str(identifier)},
                )
            elif state != 'consumed' or identifier not in inputs:
                raise ValueError('Interaction must be resolved before execution starts')
            else:
                status = await session.scalar(
                    text(
                        'SELECT status FROM agent_run WHERE interaction_id = :id ORDER BY created_at DESC, id DESC LIMIT 1',
                    ),
                    {'id': identifier},
                )
                if status != 'failed' and not (
                    request.claim is not None
                    and inputs[identifier].agent_run_id == request.claim.run
                ):
                    raise ValueError('Interaction execution has already started')
        claim = request.claim
        if claim is not None:
            await check_claim(session, claim, 'write')
        if claim is not None and any(p.update_id is not None for p in request.prompts):
            routed = origin.model_copy(
                update={'conversation_id': segment.id, 'run_id': None},
            )
            await session.execute(
                text(
                    'UPDATE agent_run SET agent=:agent, account_id=:account, conversation_id=:segment, '
                    'workspace_key=:workspace, timeout_s=:timeout, origin_scope=CAST(:origin AS jsonb), '
                    'interaction_id=:interaction, task_id=(SELECT task_id FROM interaction WHERE id=:interaction) WHERE id=:run',
                ),
                {
                    'agent': origin.agent,
                    'account': UUID(origin.account) if origin.account else None,
                    'segment': segment.id,
                    'timeout': timeout_s,
                    'origin': routed.model_dump_json(),
                    'interaction': interaction_ids[0] if interaction_ids else None,
                    'workspace': f'conv:{segment.id if segment.thread_key else chat.id}',
                    'run': claim.run,
                },
            )
        if runs is not None:
            claim = await runs.start(
                origin.model_copy(
                    update={
                        'conversation_id': segment.id,
                        'trigger_schedule_id': request.trigger_schedule_id,
                        'interaction_id': interaction_ids[0]
                        if interaction_ids
                        else None,
                        'run_id': request.parent.run
                        if request.parent
                        else origin.run_id,
                        'run_claim': request.parent,
                    },
                ),
                '\n\n'.join(prompt.text for prompt in request.prompts),
                source='chat',
                timeout_s=timeout_s,
                session=session,
            )
        transcript = ConversationTranscript(
            session,
            repository,
            self.blobs,
            chat,
            self.config.section(BLOBS).retention,
        )
        drafts = []
        roots = list[Event | int | None]()
        interaction_roots = dict[UUID, Event | int | None]()
        seen = set[UUID]()
        run_id = None if claim is None else claim.run
        trigger_input = request.parent.run if request.parent else request.run_id
        for prompt in request.prompts:
            if prompt.event_id is not None:
                if prompt.event_id not in inputs:
                    raise ValueError('Input event was not accepted in this run')
                roots.append(inputs[prompt.event_id])
                continue
            if (
                prompt.source is not None
                and trigger_input is not None
                and trigger_input in inputs
            ):
                roots.append(inputs[trigger_input])
                continue
            if prompt.interaction_id is not None:
                if prompt.interaction_id in inputs or prompt.interaction_id in seen:
                    roots.append(
                        inputs.get(prompt.interaction_id)
                        or interaction_roots.get(prompt.interaction_id),
                    )
                    continue
                seen.add(prompt.interaction_id)
            position = len(drafts)
            reply_to = None
            if prompt.interaction_id is not None:
                reply_to = await session.scalar(
                    select(EventRecord.id)
                    .where(
                        EventRecord.interaction_id == prompt.interaction_id,
                        EventRecord.kind == 'card',
                    )
                    .limit(1),
                )
            external_reply = None
            if prompt.reply_aliases and reply_to is None:
                matches = await session.scalars(
                    select(EventRecord.id)
                    .join(
                        EventMessageRecord,
                        EventMessageRecord.event_id == EventRecord.id,
                    )
                    .where(
                        EventRecord.conversation_id == segment.id,
                        EventMessageRecord.direction == 'in',
                        EventMessageRecord.external_message_id.in_(
                            prompt.reply_aliases,
                        ),
                    )
                    .limit(2),
                )
                candidates = matches.all()
                if len(candidates) == 1:
                    reply_to = candidates[0]
                else:
                    external_reply = prompt.reply_to
            elif prompt.reply_to is not None and reply_to is None:
                mapping = await DeliveryRepository(session, self.guid).lookup(
                    request.channel,
                    request.chat,
                    prompt.reply_to,
                )
                if mapping is not None:
                    target = await session.get(EventRecord, mapping.event_id)
                    if target is not None and target.conversation_id == segment.id:
                        reply_to = target.id
                    else:
                        reply_to = None
                        external_reply = prompt.reply_to
                else:
                    external_reply = prompt.reply_to
            identity = {
                'author': 'user',
                'account_id': UUID(prompt.account) if prompt.account else None,
                'actor_external_id': None
                if prompt.account
                else prompt.actor or f'{request.channel}:{request.chat}',
                'actor_name': prompt.display_name,
            }
            trigger = prompt.source is not None
            if trigger and prompt.interaction_id is None:
                identity = {'author': 'system'}
            common = dict(
                identity,
                agent_run_id=run_id,
                interaction_id=prompt.interaction_id,
                trigger_schedule_id=request.trigger_schedule_id,
                reply_to_id=reply_to,
            )
            if prompt.text or prompt.interaction_id is not None or trigger:
                body = {'text': prompt.text}
                if external_reply is not None:
                    body['external_reply'] = {
                        'channel': request.channel,
                        'chat': request.chat,
                        'message_id': external_reply,
                    }
                if prompt.source is not None:
                    body['source'] = prompt.source
                if prompt.original_text is not None:
                    body['display_text'] = prompt.original_text
                drafts.append(
                    EventDraft.model_validate(
                        dict(
                            common,
                            kind='answer'
                            if prompt.interaction_id is not None
                            else 'trigger'
                            if trigger
                            else 'message',
                            body=body,
                        ),
                    ),
                )
            for attachment in prompt.attachments:
                part = await transcript._media(attachment, prompt.actor)
                drafts.append(_draft(part, **common))
            root = position if len(drafts) > position else None
            roots.append(root)
            if prompt.interaction_id is not None:
                interaction_roots[prompt.interaction_id] = root
        events = await repository.events.append(segment.id, drafts)
        first_seq = min(
            [answer.seq for answer in inputs.values()]
            + [event.seq for event in events],
            default=segment.last_seq + 1,
        )
        reused = []
        if inputs:
            reused = list(
                await session.scalars(
                    select(EventRecord.seq).where(
                        EventRecord.conversation_id == segment.id,
                        EventRecord.author.in_(('user', 'system')),
                        EventRecord.kind.in_(('message', 'answer', 'trigger')),
                        EventRecord.interaction_id.in_(interaction_ids)
                        | EventRecord.agent_run_id.in_(
                            [
                                event.agent_run_id
                                for event in inputs.values()
                                if (
                                    event.kind == 'trigger'
                                    or event.id in request.input_events
                                )
                                and event.agent_run_id is not None
                            ],
                        ),
                    ),
                ),
            )
        last_input_seq = max(
            [
                *(event.seq for event in inputs.values()),
                *reused,
                *(event.seq for event in events),
            ],
            default=0,
        )
        if run_id is not None:
            await session.execute(
                text(
                    'UPDATE agent_run SET input_through_seq = :seq WHERE id = :run AND conversation_id = :conversation',
                ),
                {'seq': last_input_seq, 'run': run_id, 'conversation': segment.id},
            )
        snapshot = chat.model_copy(
            update={'event_conversation_id': segment.id, 'cutoff_seq': first_seq},
        )
        transcript.conversation = snapshot
        prior_events = await repository.read_events(snapshot)
        resolved_roots = tuple(
            events[root] if isinstance(root, int) else root for root in roots
        )
        for prompt, event in zip(request.prompts, resolved_roots, strict=True):
            if (
                prompt.update_id is not None
                and event is not None
                and prompt.event_id is None
            ):
                bound = await session.scalar(
                    text(
                        'UPDATE turn_input SET event_id=:event WHERE run_id=:run AND update_id=:update '
                        'AND event_id IS NULL RETURNING id',
                    ),
                    {'run': run_id, 'update': prompt.update_id, 'event': event.id},
                )
                if bound is None:
                    raise ValueError('Missing or already bound turn input')
            if prompt.message_id is not None and event is not None:
                await DeliveryRepository(session, self.guid).received(
                    event.id,
                    prompt.message_id,
                )
        input_events = tuple(event for event in resolved_roots if event is not None)
        batch = await repository.with_run_kinds(
            await repository.events.between(segment.id, first_seq, last_input_seq),
        )
        context = await repository.render_context(batch)
        account = next(
            (
                event.account_id
                for event in reversed(input_events)
                if event.author == 'user'
            ),
            None,
        )
        time_zone = resolve_time_zone(
            context.time_zones.get(account)
            if account is not None and request.channel != f'http:group:{segment.id}'
            else None,
            config_localization_defaults(self.config)[1],
        ).key
        include_user_author = request.group or len(request.participants) > 1
        prior_context = replace(
            await repository.render_context(prior_events),
            time_zone=time_zone,
            include_user_author=include_user_author,
        )
        prior = render_events(prior_events, prior_context)
        history = tuple(item.message() for item in prior)
        context = replace(
            context,
            time_zone=time_zone,
            include_user_author=include_user_author,
        )
        own_seqs = {
            *(event.seq for event in events),
            *(event.seq for event in inputs.values()),
            *(
                reused
                if any(prompt.update_id is not None for prompt in request.prompts)
                else ()
            ),
        }
        root_indices = {
            event.seq: index
            for index, event in enumerate(resolved_roots)
            if event is not None
        }
        input_order = list[int | Message]()
        ordered_times = []
        pending = []
        for event in (*batch, None):
            if event is None or event.seq in root_indices:
                rendered = render_events(pending, replace(context, apply_summary=False))
                input_order.extend(item.message() for item in rendered)
                ordered_times.extend(item.occurred_at for item in rendered)
                pending.clear()
                if event is not None:
                    index = root_indices[event.seq]
                    input_order.append(index)
                    if request.prompts[index].visible:
                        ordered_times.append(event.occurred_at)
            elif event.seq not in own_seqs:
                pending.append(
                    event.model_copy(
                        update={
                            'kind': 'trigger'
                            if event.author == 'system' and event.kind == 'message'
                            else event.kind,
                            'body': dict(event.body, media_kind='text'),
                        },
                    )
                    if isinstance(event.body, dict)
                    else event,
                )
        input_headers = []
        for prompt, own in zip(request.prompts, resolved_roots, strict=True):
            occurred = own.occurred_at if own else self.clock.now()
            if prompt.source is not None:
                input_headers.append(
                    open_tag(
                        'external',
                        {
                            'source': prompt.source,
                            'at': iso_timestamp(occurred, time_zone),
                        },
                    ),
                )
            else:
                author = (
                    (
                        author_name(own, context)
                        if own
                        else prompt.display_name or prompt.actor or 'unknown'
                    )
                    if include_user_author
                    else None
                )
                input_headers.append(
                    message_tag(occurred, author=author, time_zone=time_zone),
                )
        documents = await repository.load_document_blob_ids(snapshot)
        return TranscriptExecution(
            conversation_id=segment.id,
            first_seq=first_seq,
            last_input_seq=last_input_seq,
            claim=claim,
            trigger_schedule_id=request.trigger_schedule_id,
            interaction_id=interaction_ids[0] if interaction_ids else None,
            history=history,
            input_headers=tuple(input_headers),
            input_order=tuple(input_order),
            group=include_user_author,
            time_zone=time_zone,
            previous_at=ordered_times[-2]
            if len(ordered_times) > 1
            else prior[-1].occurred_at
            if prior
            else None,
            document_blobs=documents,
        )

    @override
    async def output(
        self,
        execution: TranscriptExecution,
        agent: str,
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
        *,
        complete: bool = True,
    ) -> TranscriptOutput:
        drafts = []
        common = {
            'author': 'agent',
            'agent': agent,
            'agent_run_id': execution.run_id,
            'interaction_id': execution.interaction_id,
            'trigger_schedule_id': execution.trigger_schedule_id,
        }
        if answer or complete:
            drafts.append(
                EventDraft.model_validate(
                    dict(
                        common,
                        body={
                            'text': answer,
                            'complete': complete,
                            'answering': execution.answering,
                        },
                    ),
                ),
            )
        for artifact in artifacts:
            part = _artifact(artifact)
            part = part.model_copy(
                update={'payload': dict(part.payload, answering=execution.answering)},
            )
            drafts.append(_draft(part, **common))
        async with self.database.transaction() as session:
            input_event = await session.scalar(
                select(EventRecord.id).where(
                    EventRecord.conversation_id == execution.conversation_id,
                    EventRecord.seq == execution.first_seq,
                ),
            )
            drafts = [
                draft.model_copy(update={'reply_to_id': input_event})
                for draft in drafts
            ]
            events = await self._repository(session).events.append(
                execution.conversation_id,
                drafts,
            )
            await check_claim(session, execution.claim, 'write')
            has_text = bool(answer or complete)
            return TranscriptOutput(
                text=events[0].id if has_text else None,
                artifacts=tuple(event.id for event in events[int(has_text) :]),
            )

    @override
    async def notice(self, request: TurnRequest, notice: Notice) -> None:
        execution = request.execution
        prompt = request.prompts[-1] if request.prompts else None
        unique = len({(item.account, item.actor) for item in request.prompts}) == 1
        await OutboxService(self.database, self.guid, self.clock).publish(
            request.channel,
            request.chat,
            notice,
            conversation_id=execution.conversation_id
            if execution
            else request.conversation_id,
            run_id=execution.run_id if execution else request.run_id,
            first_seq=execution.first_seq if execution else None,
            thread_key=request.thread_key,
            non_replay=notice.code.startswith('command.'),
            recipient={
                'account': prompt.account if prompt and unique else None,
                'language_code': prompt.language_code if prompt and unique else None,
            },
        )

    @override
    async def tool_events(
        self,
        execution: TranscriptExecution,
        agent: str,
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        drafts = tool_drafts(execution, agent, calls, results, artifacts)
        async with self.database.transaction() as session:
            await self._repository(session).events.append(
                execution.conversation_id,
                drafts,
            )
            await check_claim(
                session,
                execution.claim,
                'write' if results is None else 'result',
            )

    @override
    async def delivered(
        self,
        channel: str,
        chat: str,
        event_id: UUID,
        agent: str,
        messages: Sequence[str],
    ) -> None:
        async with self.database.transaction() as session:
            for message in messages:
                await AnchorRepository(session, self.guid, self.clock).record(
                    channel,
                    chat,
                    message,
                    'turn_reply',
                    self.clock.now(),
                    event_id=event_id,
                    agent=agent,
                )

    @override
    async def prepare(
        self,
        execution: TranscriptExecution,
        agent: str,
        ref: ModelRef,
        *,
        compact: bool = True,
    ) -> TranscriptExecution:
        async with self.database.session() as session:
            conversation = await self._repository(session).for_segment(
                execution.conversation_id,
                execution.first_seq,
                execution.summary_seq,
            )
        if conversation is None:
            return execution
        compactor = _compactor(
            self.database,
            self.guid,
            self.clock,
            self.llm,
            self.config,
            agent,
            self.logger,
        )
        zone, group = execution.time_zone, execution.group
        prepared = (
            await compactor.prepare(
                conversation,
                ref,
                time_zone=zone,
                include_user_author=group,
            )
            if compact
            else await compactor.read(
                conversation,
                time_zone=zone,
                include_user_author=group,
            )
        )
        return execution.model_copy(
            update={
                'history': prepared.messages(),
                'summary_seq': prepared.conversation.summary_seq,
            },
        )

    @asynccontextmanager
    async def _open(
        self,
        channel: str,
        chat: str,
    ) -> AsyncGenerator[ConversationTranscript]:
        async with self.database.transaction() as transaction:
            repository = self._repository(transaction)
            conversation = await repository.get_or_create(channel, chat)
            yield ConversationTranscript(
                transaction,
                repository,
                self.blobs,
                conversation,
                self.config.section(BLOBS).retention,
            )

    def _repository(self, session: AsyncSession) -> ConversationRepository:
        return ConversationRepository(session, self.guid, self.clock)


class ConversationBlobReferences(BlobReferenceSource):
    clock: ClockContract
    guid: GUIDContract

    def __init__(self, guid: GUIDContract, clock: ClockContract) -> None:
        self.clock = clock
        self.guid = guid

    @override
    async def referenced(
        self,
        session: AsyncSession,
        ids: Collection[UUID],
    ) -> frozenset[UUID]:
        return await ConversationRepository(session, self.guid, self.clock).referenced(
            ids,
        )


class ConversationAnchorService(ConversationAnchorServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock

    @override
    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        *,
        event_id: UUID | None = None,
        agent: str | None = None,
        context: Mapping[str, JsonValue] | None = None,
    ) -> UUID:
        async with self.database.transaction() as session:
            return await AnchorRepository(session, self.guid, self.clock).record(
                channel,
                chat,
                external_message_id,
                kind,
                self.clock.now(),
                event_id=event_id,
                agent=agent,
                context=context,
            )

    @override
    async def lookup(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
    ) -> ConversationAnchor | None:
        async with self.database.session() as session:
            return await AnchorRepository(session, self.guid, self.clock).lookup(
                channel,
                chat,
                external_message_id,
                self.clock.now(),
            )

    @override
    async def messages(
        self,
        channel: str,
        chat: str,
        kind: str,
        context: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        async with self.database.session() as session:
            return await AnchorRepository(session, self.guid, self.clock).messages(
                channel,
                chat,
                kind,
                context,
            )
