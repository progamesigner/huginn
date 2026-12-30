import asyncio
from collections.abc import Callable
from datetime import datetime
from operator import not_
from typing import override
from uuid import UUID

from pydantic import Field, JsonValue
from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import (
    ExecutorSelection,
    QueuedTurn,
    RunClaim,
    RunFrame,
    RunOrigin,
    RunStreamContract,
)
from app.core.channels import topic_key
from app.core.claims import unscripted
from app.core.exceptions import InternalServerError
from app.core.schema import AppValue
from app.core.streaming import SIGNALS
from app.features.agents.entities import TurnBudget, TurnPlan, TurnRequest
from app.features.blobs.contracts import BlobServiceContract
from app.features.conversations.providers import (
    ConversationRecord,
    EventConversationRecord,
    check_claim,
)
from app.features.runs.providers import AgentRunRecord, RunRepository
from lib.database import DatabaseContract
from lib.guid import GUIDContract, parse_guid
from lib.observability import Logger

from .event_reply import RunStreamReply


class HTTPInput(AppValue):
    request: TurnRequest
    discussion_runners: dict[str, ExecutorSelection] = Field(
        default_factory=dict,
        exclude_if=not_,
    )
    blobs: tuple[UUID, ...]
    owner: str

    @classmethod
    def capture(
        cls,
        request: TurnRequest,
        conversation: UUID,
        events: tuple[UUID, ...],
        blobs: tuple[UUID, ...],
        owner: str,
        *,
        discussion_runners: dict[str, ExecutorSelection] | None = None,
    ) -> HTTPInput:
        prompt = request.prompts[0]
        # Keep the transcription, but read binary data from the blobs the events already own.
        attachments = tuple(
            item.model_copy(update={'data': b''}) for item in prompt.attachments
        )
        accepted = prompt.model_copy(
            update={'event_id': events[0], 'attachments': attachments},
        )
        return cls(
            request=request.model_copy(
                update={
                    'conversation_id': conversation,
                    'prompts': (accepted,),
                    'input_events': events,
                },
            ),
            blobs=blobs,
            owner=owner,
            discussion_runners=discussion_runners or {},
        )

    async def restore(self, blobs: BlobServiceContract, claim: RunClaim) -> TurnRequest:
        prompt = self.request.prompts[0]
        attachments = []
        for identifier, item in zip(self.blobs, prompt.attachments, strict=True):
            blob = await blobs.load(identifier)
            if blob is None or blob.data is None:
                raise RuntimeError('HTTP input attachment unavailable')
            attachments.append(item.model_copy(update={'data': blob.data}))
        prompt = prompt.model_copy(update={'attachments': tuple(attachments)})
        return self.request.model_copy(update={'claim': claim, 'prompts': (prompt,)})


def fixed_route(turn: QueuedTurn) -> bool:
    """Whether the turn starts without asking a model which agent answers it."""
    # NOTE: a claim asks this, so a payload it cannot read must not raise
    match turn.payload:
        case {'request': {'policy': {'agent': str()}}}:
            return unscripted(turn)
        case _:
            return False


async def topic_busy(
    session: AsyncSession,
    channel: str,
    chat: str,
    thread_key: str,
) -> bool:
    identifier = await session.scalar(
        select(ConversationRecord.id).where(
            ConversationRecord.channel == channel,
            ConversationRecord.chat_id == chat,
        ),
    )
    if identifier is None:
        return False
    return (
        await session.scalar(
            select(AgentRunRecord.id)
            .where(
                AgentRunRecord.runtime_kind == 'api',
                AgentRunRecord.topic_key == topic_key(identifier, thread_key),
                AgentRunRecord.finished_at.is_(None),
            )
            .limit(1),
        )
        is not None
    )


async def enqueue(
    session: AsyncSession,
    guid: GUIDContract,
    now: datetime,
    segment: EventConversationRecord,
    request: TurnRequest,
) -> AgentRunRecord:
    prompt = request.prompts[0]
    selection = request.policy.selection
    agent = request.policy.agent or (selection.fallback if selection else None)
    if agent is None or agent not in request.policy.allowed:
        raise ValueError('No permitted HTTP agent')
    origin = RunOrigin(
        conversation_id=segment.id,
        agent=agent,
        actor=prompt.actor,
        channel=request.channel,
        chat=request.chat,
        thread_key=segment.thread_key,
        account=prompt.account,
        handle=prompt.handle,
        memory_scope=prompt.memory_scope,
        bindings=prompt.bindings,
        denied_tools=tuple(request.denied_tools),
    )
    workspace = segment.id if segment.thread_key else segment.chat_id
    run = AgentRunRecord(
        id=guid.generate(),
        chat_id=segment.chat_id,
        conversation_id=segment.id,
        topic_key=topic_key(segment.chat_id, segment.thread_key),
        account_id=parse_guid(prompt.account),
        agent=agent,
        runtime_kind='api',
        kind='turn',
        status='queued',
        workspace_key=f'conv:{workspace}',
        prompt=prompt.text,
        payload={},
        origin_scope=origin.model_dump(mode='json'),
        depth=0,
        notify_policy='none',
        timeout_s=int(TurnBudget().turn_timeout),
        max_attempts=3,
        not_before_at=now,
        created_by=f'http:{request.channel}',
        created_at=now,
        updated_at=now,
    )
    session.add(run)
    await session.flush()
    await RunRepository(session, guid).wake('queued')
    return run


async def routed(session: AsyncSession, claim: RunClaim, plan: TurnPlan) -> None:
    await check_claim(session, claim, 'write')
    origin = plan.origin.model_copy(
        update={'conversation_id': plan.request.conversation_id, 'run_id': None},
    )
    await session.execute(
        update(AgentRunRecord)
        .where(AgentRunRecord.id == claim.run)
        .values(
            agent=origin.agent,
            origin_scope=origin.model_dump(mode='json'),
            timeout_s=plan.timeout_s,
        ),
    )


class WorkerReply(RunStreamReply):
    def __init__(
        self,
        stream: RunStreamContract,
        claim: RunClaim,
        owner: str,
        database: DatabaseContract,
        *,
        blobs: BlobServiceContract,
        grant_owner: str,
    ) -> None:
        super().__init__(stream, claim.run, owner, blobs=blobs, grant_owner=grant_owner)
        self.claim = claim
        self.database = database

    @override
    async def emit(
        self,
        event: str,
        data: dict[str, JsonValue],
        ending: str | None = None,
    ) -> None:
        async with self.database.transaction() as session:
            await check_claim(session, self.claim, 'write')
            async with asyncio.timeout(5):
                if event == 'retry':
                    if not await self.stream.append(
                        str(self.run),
                        self.owner,
                        [RunFrame(event=event, data=data)],
                    ):
                        raise RuntimeError('Retry frame unavailable')
                else:
                    await super().emit(event, data, ending)

    @override
    async def finish(self) -> None:
        # Only a committed outcome may end the stream.
        self.finished = True


class HTTPOutcomes:
    after: tuple[datetime, UUID] | None = None
    task: asyncio.Task[None] | None

    def __init__(
        self,
        database: Callable[[], DatabaseContract],
        stream: Callable[[], RunStreamContract],
        logger: Logger,
    ) -> None:
        self.database = database
        self.stream = stream
        self.logger = logger
        self.task = None

    async def start(self) -> None:
        self.task = asyncio.create_task(self._watch())

    async def dispose(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _watch(self) -> None:
        while True:
            with SIGNALS.subscribe('http:finished') as wake:
                try:
                    if await self.drain():
                        continue
                except Exception as error:
                    self.logger.warning(
                        'HTTP stream recovery failed (%s)',
                        type(error).__name__,
                        exc_info=(
                            RuntimeError,
                            RuntimeError(type(error).__name__),
                            None,
                        ),
                    )
                try:
                    await asyncio.wait_for(wake.wait(), 5)
                except TimeoutError:
                    pass

    async def drain(self, stream: str | None = None, owner: str | None = None) -> bool:
        for _ in range(16):
            result = await self._publish(stream, owner)
            if result is not False or stream is not None:
                return bool(result)
        return False

    async def recover(self, stream: str, owner: str) -> bool:
        result = await self._publish(stream, owner)
        if result is False:
            raise InternalServerError('Run stream unavailable')
        return bool(result)

    async def _publish(self, stream: str | None, owner: str | None) -> bool | None:
        """Return None for no marker, False for an ending still waiting for Redis."""
        pending = select(AgentRunRecord).where(
            AgentRunRecord.runtime_kind == 'api',
            AgentRunRecord.kind == 'turn',
            AgentRunRecord.topic_key.is_not(None),
            AgentRunRecord.created_by.startswith('http:'),
            AgentRunRecord.finished_at.is_not(None),
            AgentRunRecord.output['http_pending'].is_not(None),
        )
        if stream is not None:
            pending = pending.where(
                AgentRunRecord.id == parse_guid(stream),
                AgentRunRecord.created_by == f'http:{owner}',
            )
        elif self.after is not None:
            pending = pending.where(
                tuple_(AgentRunRecord.finished_at, AgentRunRecord.id) > self.after,
            )
        async with self.database().transaction() as session:
            row = await session.scalar(
                pending.order_by(AgentRunRecord.finished_at, AgentRunRecord.id)
                .limit(1)
                .with_for_update(key_share=True, skip_locked=stream is None),
            )
            if (
                row is None
                or not isinstance(row.output, dict)
                or row.finished_at is None
            ):
                if stream is None:
                    self.after = None
                return None
            # A full index can block a new stream while existing streams can still finish.
            if stream is None:
                self.after = (row.finished_at, row.id)
            ending = (
                'done'
                if row.status == 'succeeded'
                else 'cancelled'
                if row.status == 'cancelled'
                else 'error'
            )
            async with asyncio.timeout(5):
                written = await self.stream().append(
                    str(row.id),
                    row.created_by.removeprefix('http:'),
                    [RunFrame(event=ending, data={})],
                    ending,
                )
            if not written:
                return False
            output = dict(row.output)
            if stream is None:
                self.after = None
            del output['http_pending']
            row.output = output or None
            return True
