from collections.abc import AsyncGenerator, AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ReplyArtifact
from app.core.config.registry import HuginnConfig
from app.features.agents.config import (
    AGENTS,
    DEFAULTS,
    load_instructions,
    resolve_selection,
)
from app.features.agents.contracts import TranscriptServiceContract
from app.features.agents.entities import (
    PromptAttachment,
    RoutingContext,
    RoutingHistory,
    RoutingTurn,
    TurnPrompt,
)
from app.features.blobs.config import BLOBS, RetentionConfig
from app.features.blobs.contracts import BlobReferenceSource, BlobServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.llm import LLMContract, Message, ModelRef
from lib.observability import Logger
from lib.temporal import ClockContract

from .compaction import (
    CompactionService,
    SummaryOutput,
    replay_messages,
    summary_message,
)
from .config import COMPACTION
from .contracts import (
    ConversationAnchorServiceContract,
    ConversationServiceContract,
)
from .entities import Conversation, ConversationAnchor, Part, Turn
from .repositories import ConversationRepository
from .repositories.anchors import AnchorRepository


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
        payload = await self.repository.load_current_summary(self.conversation)
        turns = await self.repository.load_turns_since_summary(self.conversation)
        summary = (
            None
            if payload is None
            else SummaryOutput.model_validate(payload, strict=False)
        )

        return (
            *(() if summary is None else (summary_message(summary),)),
            *replay_messages(turns),
        )

    async def record(
        self,
        agent: str,
        prompts: Sequence[TurnPrompt],
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
    ) -> None:
        parts = []
        for prompt in prompts:
            if prompt.text:
                payload = {'text': prompt.text, 'actor': prompt.actor}
                if prompt.original_text is not None:
                    payload['display_text'] = prompt.original_text
                parts.append(
                    Part(
                        role='user',
                        kind=_TEXT,
                        payload=payload,
                    ),
                )
            for attachment in prompt.attachments:
                parts.append(await self._media(attachment, prompt.actor))

        if answer:
            parts.append(Part(role='assistant', kind=_TEXT, payload={'text': answer}))
        parts.extend(_artifact(artifact) for artifact in artifacts)

        await self.repository.append_turn(self.conversation, agent, parts)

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
    async def compact(self, channel: str, chat: str) -> bool:
        async with self.database.transaction() as session:
            repository = ConversationRepository(session, self.guid, self.clock)
            conversation = await repository.find_by_chat(channel, chat)
            if conversation is None:
                return False
            agent = await repository.latest_agent(conversation)
            configured = (
                None if agent is None else self.config.section(AGENTS).root.get(agent)
            )
            if configured is None:
                self.logger.warning(
                    'Conversation %s has no configured latest agent %r',
                    conversation.id,
                    agent,
                )
                return False

            ref = resolve_selection(
                configured.provider,
                configured.model,
                self.config.section(DEFAULTS),
            )
            service = CompactionService(
                self.llm,
                repository,
                instructions=load_instructions(configured),
                instruction=self.config.section(COMPACTION).summary_prompt,
                logger=self.logger,
            )
            result = await service.force(conversation, ref)

        return result.compacted

    @override
    async def reset(self, channel: str, chat: str) -> bool:
        async with self.database.transaction() as session:
            repository = ConversationRepository(session, self.guid, self.clock)
            conversation = await repository.find_by_chat(channel, chat)
            if conversation is None:
                return False
            reset = await repository.reset(conversation, conversation.compact_version)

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
    ) -> tuple[tuple[RoutingTurn, ...], str | None]:
        if limit <= 0:
            return (), None
        async with self.database.session() as session:
            repository = self._repository(session)
            conversation = await repository.find_by_chat(channel, chat)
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

    @override
    async def record(
        self,
        channel: str,
        chat: str,
        agent: str,
        prompts: Sequence[TurnPrompt],
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
    ) -> None:
        async with self._open(channel, chat) as transcript:
            await transcript.record(agent, prompts, answer, artifacts)

    @override
    async def maintain(
        self,
        channel: str,
        chat: str,
        agent: str,
        ref: ModelRef,
    ) -> None:
        async with self.database.transaction() as session:
            repository = self._repository(session)
            conversation = await repository.get_or_create(channel, chat)
            configured = self.config.section(AGENTS).root[agent]
            service = CompactionService(
                self.llm,
                repository,
                instructions=load_instructions(configured),
                instruction=self.config.section(COMPACTION).summary_prompt,
                logger=self.logger,
            )
            result = await service.maybe_compact(conversation, ref)

        if result.compacted:
            self.logger.info('Compacted conversation %s', conversation.id)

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
        agent: str | None = None,
        context: Mapping[str, JsonValue] | None = None,
    ) -> UUID:
        async with self.database.transaction() as session:
            return await AnchorRepository(session, self.guid).record(
                channel,
                chat,
                external_message_id,
                kind,
                self.clock.now(),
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
            return await AnchorRepository(session, self.guid).lookup(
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
            return await AnchorRepository(session, self.guid).messages(
                channel,
                chat,
                kind,
                context,
            )
