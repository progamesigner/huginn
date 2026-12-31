import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from datetime import timedelta
from typing import Literal, override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    MessageNotSentError,
    MessageOptions,
    ReplyArtifact,
)
from app.contracts.notices import Notice
from app.contracts.runs import (
    ANCHOR,
    RUN_LEASE,
    ClaimGateContract,
    ExecutorTarget,
    RunEnding,
    RunFrame,
    RunStreamContract,
    ScheduledTurnContract,
)
from app.contracts.tasks import TaskLifecycleContract
from app.core.config.registry import HuginnConfig
from app.core.cursors import Cursor
from app.core.executors import executor_selection, unique_executor_targets
from app.features.blobs.config import BLOBS
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.entities import Blob, BlobKind
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.providers import (
    EventDraft,
    EventRepository,
    OutboxService,
    bind_conversation,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.notices.providers import (
    artifact_failure_notice,
    notice_body,
    render_notice,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import EXECUTOR, RUNNERS
from .contracts import RunServiceContract
from .cooldowns import ExecutorCooldowns
from .entities import (
    ADMIN,
    TURN,
    Artifact,
    Attempt,
    ClaimedAttempt,
    FailureReason,
    Lease,
    Outcome,
    Published,
    Run,
    RunDetail,
    RunEvent,
    RunInput,
    RunPage,
    RunScope,
    RunSpec,
    RunStatus,
    Steer,
)
from .events import EventSequence
from .exceptions import (
    ForbiddenExecutorError,
    InvalidRunError,
    RunBlobNotFoundError,
    RunNotFoundError,
)
from .repositories import RunRepository
from .repositories.background import TurnRepository
from .sources.sqlalchemy import AgentRunRecord

# NOTE: how long an executor rests when its runner says rate limited but not for how long
COOLDOWN = timedelta(minutes=5)
# NOTE: a missed NOTIFY or a run whose not_before just passed waits at most this long
POLL = 5.0
# NOTE: nothing tells a waiting runner that a lock is gone, so it looks again this soon
RETRY = 0.2
# NOTE: channel operations must not hold a run API call indefinitely
ANNOUNCE = 5.0
CANCEL = 'Cancel'
PROGRESS_DELAY = 30.0
# NOTE: a woken worker waits this long for webhooks, so a slow Redis stops no turn
SETTLE = 0.05


class Wakeup:
    event: asyncio.Event

    def __init__(self) -> None:
        self.event = asyncio.Event()

    def current(self) -> asyncio.Event:
        return self.event

    def fire(self) -> None:
        self.event.set()
        self.event = asyncio.Event()


class Signals(ClaimGateContract):
    queued: Wakeup
    finished: Wakeup
    cancelled: Wakeup
    webhooks: set[asyncio.Future[None]]

    def __init__(self) -> None:
        self.webhooks = set()
        self.queued = Wakeup()
        self.finished = Wakeup()
        self.cancelled = Wakeup()

    @override
    @contextmanager
    def accepting(self) -> Generator[None]:
        settled = asyncio.get_running_loop().create_future()
        self.webhooks.add(settled)
        try:
            yield
        finally:
            self.webhooks.discard(settled)
            settled.set_result(None)

    async def accepted(self) -> None:
        """Wait for the webhooks under way now, not for those that follow."""
        if self.webhooks:
            await asyncio.wait(self.webhooks, timeout=SETTLE)


def _owner(run: UUID) -> str:
    """The grant owner that lets a run read a file."""
    return f'run:{run}'


def _made(run: UUID) -> str:
    """The grant owner that lists the files a run made, apart from those it read."""
    return f'artifacts:{run}'


def blob_kind(mime: str) -> BlobKind:
    family = mime.partition('/')[0]
    if family == 'image':
        return 'image'
    if family == 'audio':
        return 'audio'
    if family == 'video':
        return 'video'
    return 'document'


def _summary(output: JsonValue) -> str:
    if isinstance(output, str):
        text = output
    elif isinstance(output, dict) and isinstance(output.get('summary'), str):
        text = str(output['summary'])
    # NOTE: a runner that answers like a turn reports {text, session}
    elif isinstance(output, dict) and isinstance(output.get('text'), str):
        text = str(output['text'])
    elif output is None:
        return ''
    else:
        text = json.dumps(output, ensure_ascii=False)
    return text


def check_run(
    config: HuginnConfig,
    scope: RunScope,
    kind: str,
    executors: Sequence[ExecutorTarget],
) -> None:
    if not kind.strip():
        raise InvalidRunError('a run needs a kind')
    if not executors:
        raise InvalidRunError('a run needs at least one executor')
    runners = config.section(RUNNERS).root
    try:
        unique_executor_targets(executors)
    except ValueError as error:
        raise InvalidRunError(str(error)) from error
    for value in executors:
        executor = executor_selection(value).executor
        if len(executor) > 200 or EXECUTOR.fullmatch(executor) is None:
            raise InvalidRunError(f'{executor!r} is not an executor name')
        if scope.executors is not None and executor not in scope.executors:
            raise ForbiddenExecutorError(
                f'{scope.creator} may not queue runs for {executor!r}',
            )
        # NOTE: refused now, rather than left queued until it expires unclaimed
        if executor.partition('/')[0] not in runners:
            raise InvalidRunError(f'no configured runner claims for {executor!r}')


class RunService(RunServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        notifier: ChannelNotifierContract | None,
        logger: Logger,
        signals: Signals,
        cooldowns: ExecutorCooldowns,
        sequence: EventSequence,
        stream: Callable[[], RunStreamContract | None] = lambda: None,
        blobs: Callable[[], BlobServiceContract | None] = lambda: None,
        anchors: Callable[[], ConversationAnchorServiceContract | None] = lambda: None,
        turns: Callable[[], ScheduledTurnContract | None] = lambda: None,
        announce_after: float = PROGRESS_DELAY,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
        tasks: Callable[[], TaskLifecycleContract | None] = lambda: None,
    ) -> None:
        self.tasks = tasks
        self.interactions = interactions
        self.announce_after = announce_after
        self.turns = turns
        self._tasks = set[asyncio.Task[None]]()
        self.anchors = anchors
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.notifier = notifier
        self.logger = logger
        self.signals = signals
        self.cooldowns = cooldowns
        self.sequence = sequence
        self.stream = stream
        self.blobs = blobs

    async def dispose(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    @override
    async def create(self, scope: RunScope, spec: RunSpec) -> tuple[Run, bool]:
        spec = spec.model_copy(
            update={
                'executors': tuple(scope.select(value) for value in spec.executors),
            },
        )
        if spec.job:
            origin = spec.origin_scope
            if scope.executors is not None and 'huginn' not in scope.executors:
                raise ForbiddenExecutorError('This agent may not queue jobs on huginn.')
            if (
                origin is None
                or spec.kind != 'job'
                or spec.executors
                or spec.origin != (origin.channel, origin.chat)
                or scope.creator != f'agent:{origin.agent}'
                or (scope.channel, scope.chat, scope.thread_key)
                != (origin.channel, origin.chat, origin.thread_key)
            ):
                raise InvalidRunError('A job needs its originating chat.')
            if origin.depth >= 5:
                raise InvalidRunError('Jobs may nest only five levels deep.')
            spec = spec.model_copy(
                update={
                    'origin_scope': origin.model_copy(
                        update={'depth': origin.depth + 1},
                    ),
                },
            )
        else:
            self._check(scope, spec)
        names = await self._readable(scope, spec.inputs)
        now = self.clock.now()
        expires_at = None
        if spec.expires_after is not None:
            expires_at = (spec.not_before or now) + spec.expires_after
        async with self.database.transaction() as transaction:
            run, created = await RunRepository(transaction, self.guid).create(
                spec,
                f'job:{scope.creator}' if spec.job else scope.creator,
                expires_at,
                now,
            )
            # NOTE: in the run's own transaction, so no runner claims it without its inputs
            if created and (blobs := self.blobs()) is not None:
                for blob, name in names.items():
                    await blobs.grant(
                        blob,
                        _owner(run.id),
                        filename=name,
                        transaction=transaction,
                    )
        # NOTE: open from the start, so its creator can follow it before any runner claims it
        if created and run.runtime == 'runner' and run.origin_channel is not None:
            await self._keep(run.id, run.origin_channel)
        return run, created

    async def _readable(
        self,
        scope: RunScope,
        inputs: Sequence[UUID],
    ) -> dict[UUID, str | None]:
        """The inputs the creator may hand on, with the names it knows them by."""
        if not inputs:
            return {}
        blobs = self.blobs()
        if blobs is None:
            raise InvalidRunError('this deployment cannot keep files for runs')
        names = dict[UUID, str | None]()
        for blob in inputs:
            if scope.unrestricted:
                found = await blobs.head(blob)
                names[blob] = None if found is None else found.filename
                if found is None:
                    raise RunBlobNotFoundError(f'no blob {blob} to hand to the run')
                continue
            grant = (
                None
                if scope.channel is None
                else await blobs.granted(blob, scope.channel)
            )
            if grant is None:
                raise RunBlobNotFoundError(f'no blob {blob} for this caller')
            names[blob] = grant.filename
        return names

    @override
    async def list(
        self,
        scope: RunScope,
        *,
        statuses: Sequence[RunStatus] = (),
        kind: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> RunPage:
        cursor_scope = scope.model_dump(mode='json')
        cursor_scope['executors'] = (
            None if scope.executors is None else sorted(scope.executors)
        )
        cursor_scope['agents'] = None if scope.agents is None else sorted(scope.agents)
        paging_scope = dict[str, JsonValue](
            {
                'scope': cursor_scope,
                'status': [str(status) for status in sorted(set(statuses))],
                'kind': kind,
                'skip_kinds': [str(kind) for kind in sorted(set(skip_kinds))],
            },
        )
        paging = Cursor('runs', paging_scope)
        before = paging.decode_time_uuid(cursor) if cursor is not None else None
        async with self.database.session() as session:
            runs, last = await RunRepository(session, self.guid).page(
                scope,
                statuses=statuses,
                kind=kind,
                limit=limit,
                before=before,
                skip_kinds=skip_kinds,
            )
        return RunPage(
            runs=tuple(runs),
            next_cursor=None
            if last is None
            else paging.encode([last[0].isoformat(), str(last[1])]),
        )

    @override
    async def get(self, scope: RunScope, id: UUID, wait: float = 0) -> RunDetail:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            # NOTE: taken before the query, so a NOTIFY during it is not lost
            woken = self.signals.finished.current()
            async with self.database.session() as session:
                detail = await RunRepository(session, self.guid).detail(scope, id)
            if detail is None:
                raise RunNotFoundError(f'run {id} does not exist')
            remaining = deadline - loop.time()
            if detail.run.finished_at is not None or remaining <= 0:
                return detail
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), min(remaining, POLL))

    @override
    async def recent(
        self,
        scope: RunScope,
        id: UUID,
        limit: int = 5,
    ) -> tuple[RunFrame, ...]:
        run = (await self.get(scope, id)).run
        if run.runtime != 'runner':
            return ()
        stream = self.stream()
        if stream is None or run.origin_channel is None:
            return ()
        return await stream.recent(str(id), run.origin_channel, limit)

    @override
    async def cancel(self, scope: RunScope, id: UUID) -> Run:
        async with self.database.transaction() as transaction:
            run = await self.stop(transaction, scope, id)
        await self.stopped(run)
        return run

    @override
    async def stop(self, session: AsyncSession, scope: RunScope, id: UUID) -> Run:
        repository = RunRepository(session, self.guid, self.interactions())
        current = await repository.detail(scope, id)
        if (
            current is not None
            and current.run.chat_id is not None
            and current.run.conversation_id is not None
        ):
            await bind_conversation(
                session,
                self.guid,
                current.run.chat_id,
                self.clock.now(),
                conversation_id=current.run.conversation_id,
            )
        run = await repository.cancel(scope, id, self.clock.now())
        if run is None:
            raise RunNotFoundError(f'run {id} does not exist')
        await self._queue_controls(session, run)
        return run

    @override
    async def stopped(self, run: Run) -> None:
        # NOTE: a running run ends when its runner reports, which closes the stream then
        if run.finished_at is not None:
            await self._close(run, run.status)

    @override
    def runner(self, token: str) -> str | None:
        for name, runner in self.config.section(RUNNERS).root.items():
            if hmac.compare_digest(runner.token.get_secret_value(), token):
                return name
        return None

    @override
    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        wait: float,
        hung_up: Callable[[], Awaitable[bool]] | None = None,
    ) -> ClaimedAttempt | None:
        if (
            runner not in self.config.section(RUNNERS).root
            or not executors
            or any(
                len(executor) > 200
                or EXECUTOR.fullmatch(executor) is None
                or executor.partition('/')[0] != runner
                for executor in executors
            )
        ):
            raise ForbiddenExecutorError(
                f'runner {runner!r} may only claim executors under {runner}/',
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            if hung_up is not None and await hung_up():
                return None
            woken = self.signals.queued.current()
            now = self.clock.now()
            async with self.database.transaction() as transaction:
                repository = RunRepository(transaction, self.guid)
                targets = await repository.claim_targets(executors)
                cooled = await self.cooldowns.cooled(targets, now)
                claimed = (
                    await repository.claim(
                        runner,
                        executors,
                        # NOTE: read again, since the queries before it may have waited
                        self.clock.now(),
                        RUN_LEASE,
                        cooled,
                        checked=targets,
                    )
                    if targets
                    else None
                )
                # NOTE: the token has not left this process, so undoing the claim is safe
                if claimed is not None and hung_up is not None and await hung_up():
                    await transaction.rollback()
                    return None
                if claimed is not None:
                    # NOTE: read before the commit, so that a failure gives the claim back
                    inputs = await self._inputs(claimed.run.id, transaction)
                    payload = await self._briefed(claimed.run, transaction)
                    run = claimed.run.model_copy(
                        update={'inputs': inputs, 'payload': payload},
                    )
                    claimed = claimed.model_copy(update={'run': run})
            remaining = deadline - loop.time()
            if claimed is not None:
                attempt = claimed.attempt
                await self._show(
                    claimed.run,
                    [
                        RunFrame(
                            event='attempt',
                            data={
                                'number': attempt.number,
                                'executor': attempt.executor,
                                'model': attempt.model,
                                'runner': attempt.runner,
                            },
                        ),
                    ],
                )
                self._announce_later(claimed.run, attempt)
                return claimed
            if remaining <= 0:
                return None
            pause = RETRY if repository.contended else POLL
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), min(remaining, pause))

    async def _briefed(self, run: Run, transaction: AsyncSession) -> JsonValue:
        """The payload with what is true of its task now, which is never stored."""
        tasks, payload = self.tasks(), run.payload
        if (
            (run.origin_scope is not None and run.origin_scope.discussion)
            or tasks is None
            or not isinstance(payload, dict)
            or not isinstance(prompt := payload.get('prompt'), str)
            or (brief := await tasks.brief(run.id, transaction)) is None
        ):
            return payload
        return {**payload, 'prompt': f'{brief}\n\n{prompt}'}

    @override
    async def publish(
        self,
        attempt: UUID,
        token: str,
        events: Sequence[RunEvent],
    ) -> Published:
        running, run = await self._holding(attempt, token)
        last = await self.sequence.last(attempt)
        fresh = sorted(
            (event for event in events if event.seq > last),
            key=lambda event: event.seq,
        )
        if not fresh:
            return Published(accepted=last)
        if self.stream() is None or run.origin_channel is None:
            await self.sequence.advance(attempt, fresh[-1].seq)
            return Published(accepted=fresh[-1].seq)
        shown = await self._show(
            run,
            [
                RunFrame(
                    event=event.event,
                    checkpoint=self.sequence.checkpoint(attempt, event.seq),
                    # NOTE: the source is Huginn's to say, whatever the runner claims
                    data={
                        **event.data,
                        'executor': running.executor,
                        'attempt': running.number,
                    },
                )
                for event in fresh
            ],
        )
        # Another publisher may have won the append, or its Redis reply may have been lost.
        if shown < len(fresh):
            return Published(accepted=await self.sequence.last(attempt))
        return Published(accepted=fresh[shown - 1].seq)

    async def _inputs(
        self,
        run: UUID,
        transaction: AsyncSession,
    ) -> tuple[RunInput, ...]:
        blobs = self.blobs()
        if blobs is None:
            return ()
        inputs = list[RunInput]()
        for grant in await blobs.granted_to(_owner(run), transaction):
            found = await blobs.head(grant.blob_id, transaction)
            if found is not None:
                inputs.append(
                    RunInput(
                        blob=found.id,
                        mime=found.mime,
                        size=found.size,
                        name=grant.filename,
                    ),
                )
        return tuple(inputs)

    @override
    async def fetch(self, attempt: UUID, token: str, blob: UUID) -> Blob:
        _, run = await self._holding(attempt, token)
        blobs = self.blobs()
        grant = None if blobs is None else await blobs.granted(blob, _owner(run.id))
        found = None if blobs is None or grant is None else await blobs.load(blob)
        # NOTE: absent and forbidden answer alike, so an id says nothing about others
        if grant is None or found is None or found.data is None:
            raise RunBlobNotFoundError(f'no blob {blob} for this run')
        return found.model_copy(update={'filename': grant.filename})

    @override
    async def attach(
        self,
        attempt: UUID,
        token: str,
        mime: str,
        data: bytes,
        name: str | None = None,
    ) -> Artifact:
        running, run = await self._holding(attempt, token)
        if run.origin_scope and run.origin_scope.discussion:
            raise InvalidRunError('Discussion runners return text only')
        blobs = self.blobs()
        if blobs is None:
            raise InvalidRunError('this deployment cannot keep files for runs')
        kind = blob_kind(mime)
        blob = await blobs.save(
            mime,
            data,
            kind=kind,
            ttl=self.config.section(BLOBS).retention.generated,
        )
        await blobs.grant(blob.id, _owner(run.id), filename=name)
        await blobs.grant(blob.id, _made(run.id), filename=name)
        if run.origin_channel is not None:
            await blobs.grant(blob.id, run.origin_channel, filename=name)
        artifact = Artifact(
            blob=blob.id,
            kind=kind,
            mime=blob.mime,
            size=blob.size,
            name=name,
            url=f'/v1/blobs/{blob.id}',
        )
        data_ = artifact.model_dump(mode='json')
        await self._show(
            run,
            [
                RunFrame(
                    event='attachment',
                    data={
                        **data_,
                        'executor': running.executor,
                        'attempt': running.number,
                    },
                ),
            ],
        )
        return artifact

    @override
    async def artifacts(self, run: UUID) -> tuple[ReplyArtifact, ...]:
        blobs = self.blobs()
        if blobs is None:
            return ()
        made = list[ReplyArtifact]()
        for grant in await blobs.granted_to(_made(run)):
            blob = await blobs.load(grant.blob_id)
            # NOTE: a file past its retention is gone; the rest still go out
            if blob is None or blob.data is None:
                continue
            made.append(
                ReplyArtifact(
                    blob=str(blob.id),
                    kind=blob.kind,
                    mime=blob.mime,
                    size=blob.size,
                    data=blob.data,
                    name=grant.filename,
                ),
            )
        return tuple(made)

    async def _holding(self, attempt: UUID, token: str) -> tuple[Attempt, Run]:
        async with self.database.session() as session:
            held = await RunRepository(session, self.guid).holding(attempt, token)
        if held is None:
            raise RunNotFoundError(f'attempt {attempt} is not held with this token')
        return held

    @override
    async def steer(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID | None = None,
        *,
        forwarded: bool = False,
        steer_id: UUID | None = None,
    ) -> Steer:
        async with self.database.transaction() as transaction:
            repository = RunRepository(transaction, self.guid)
            existing = await repository.detail(scope, id)
            if (
                existing is not None
                and existing.run.chat_id is not None
                and existing.run.conversation_id is not None
            ):
                await bind_conversation(
                    transaction,
                    self.guid,
                    existing.run.chat_id,
                    self.clock.now(),
                    conversation_id=existing.run.conversation_id,
                )
                if steer_id is not None:
                    prior = await repository.prior_steer(id, steer_id)
                    if prior is not None:
                        return prior
            steer = await repository.steer(
                scope,
                id,
                text,
                account,
                self.clock.now(),
                steer_id=steer_id,
            )
            if (
                not forwarded
                and steer is not None
                and existing is not None
                and existing.run.conversation_id is not None
            ):
                await EventRepository(transaction, self.guid, self.clock).append(
                    existing.run.conversation_id,
                    [
                        EventDraft(
                            kind='steer',
                            author='user',
                            account_id=account,
                            actor_external_id=scope.creator
                            if account is None
                            else None,
                            agent_run_id=id,
                            body={'text': text},
                        ),
                    ],
                )
        if steer is None:
            raise RunNotFoundError(f'run {id} does not exist')
        return steer

    @override
    async def follow_up(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID,
        message_id: str,
    ) -> Run:
        now = self.clock.now()
        async with self.database.transaction() as transaction:
            repository = RunRepository(transaction, self.guid)
            spec = await repository.follow_up(scope, id, text, account, message_id)
            if spec is None or spec.origin_scope is None:
                raise RunNotFoundError(f'run {id} leaves no task to carry on')
            # NOTE: the executors were allowed when the run was queued; they must still exist
            self._check(scope.model_copy(update={'executors': None}), spec)
            run, created = await repository.create(
                spec,
                f'agent:{spec.origin_scope.agent}',
                now + timedelta(days=1),
                now,
            )
            if created and run.conversation_id is not None:
                [said] = await EventRepository(
                    transaction,
                    self.guid,
                    self.clock,
                ).append(
                    run.conversation_id,
                    [
                        EventDraft(
                            kind='steer',
                            author='user',
                            account_id=account,
                            agent_run_id=run.id,
                            body={'text': text},
                        ),
                    ],
                )
                # NOTE: the reply is the run's prompt already, so its history stops before it
                await repository.covers(run.id, said.seq - 1)
        if created and run.origin_channel is not None:
            await self._keep(run.id, run.origin_channel)
        return run

    @override
    async def renew(
        self,
        attempt: UUID,
        token: str,
        consumed: Sequence[UUID] = (),
    ) -> Lease:
        async with self.database.transaction() as transaction:
            renewed = await RunRepository(transaction, self.guid).renew(
                attempt,
                token,
                self.clock,
                RUN_LEASE,
                consumed,
            )
        if renewed is None:
            raise RunNotFoundError(f'attempt {attempt} is not held with this token')
        lease, _ = renewed
        return lease

    @override
    async def report(
        self,
        attempt: UUID,
        token: str,
        status: Literal['succeeded', 'failed'],
        *,
        output: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
        reason: FailureReason | None = None,
        scope: Literal['executor', 'model'] = 'executor',
    ) -> Outcome:
        if status == 'failed' and reason == 'rate_limited':
            retry_after, error = await self._rest(
                attempt,
                token,
                retry_after,
                error,
                scope,
            )
        lost = None
        if status == 'failed' and reason == 'session_lost':
            # NOTE: work that had begun could happen twice, so only an untouched attempt repeats
            lost = 'begun' if await self.sequence.last(attempt) else 'untouched'
            retry_after = None
        async with self.database.transaction() as transaction:
            reported = await RunRepository(
                transaction,
                self.guid,
                self.interactions(),
            ).report(
                attempt,
                token,
                status,
                self.clock.now(),
                output=output,
                error=error,
                retry_after=retry_after,
                lost=lost,
            )
            if reported is not None and reported[2] is not None:
                await self._queue_controls(transaction, reported[2])
            delivery = (
                await self._plan_end(transaction, reported[1])
                if reported is not None and reported[1] is not None
                else None
            )
        if reported is None:
            raise RunNotFoundError(f'attempt {attempt} is not held with this token')
        outcome, ended, run = reported
        if run is not None:
            await self._close(run, outcome.run)
        if ended is not None:
            await self._tell(ended, delivery)
        return outcome

    @override
    async def sweep(self) -> None:
        async with self.database.transaction() as transaction:
            repository = RunRepository(transaction, self.guid, self.interactions())
            ended, requeued = await repository.sweep(self.clock.now())
            for run in (*ended, *requeued):
                await self._queue_controls(transaction, run)
            deliveries = {
                run.id: await self._plan_end(transaction, run)
                for run in ended
                if run.runtime != 'api' or run.kind != 'job'
            }
            unended = await repository.unended_streams()
        # NOTE: the database says which runs go on, so their streams live as long as they do
        for run, owner in unended:
            await self._keep(run, owner)
        for run in ended:
            await self._close(run, run.status)
            if run.id in deliveries:
                await self._tell(run, deliveries[run.id])
        for run in requeued:
            await self._close(run, run.status)

    @override
    async def running(self, token: str) -> Run | None:
        async with self.database.session() as session:
            return await RunRepository(session, self.guid).running(token)

    @override
    async def notify(self, token: str, text: str) -> None:
        run = await self.running(token)
        if run is None:
            raise RunNotFoundError('no running attempt holds this token')
        if run.origin_channel is None or run.origin_chat is None:
            raise RunNotFoundError(f'run {run.id} has no conversation to notify')
        if self.notifier is None:
            raise RunNotFoundError('no channel can deliver notifications')
        notice = Notice(code='run_notification', params={'text': text})
        event = await self._notice(run, notice)
        await self.notifier.notify(
            run.origin_channel,
            run.origin_chat,
            render_notice(notice, 'en'),
            event_id=event,
        )

    async def _notice(
        self,
        run: Run,
        text: str | Notice,
        options: MessageOptions | None = None,
    ) -> UUID | None:
        if run.conversation_id is None:
            return None
        notice = (
            text
            if isinstance(text, Notice)
            else Notice(code='run_notification', params={'text': text})
        )
        async with self.database.transaction() as session:
            return await self._write_notice(session, run, notice, options)

    async def _write_notice(
        self,
        session: AsyncSession,
        run: Run,
        notice: Notice,
        options: MessageOptions | None,
    ) -> UUID | None:
        if run.conversation_id is None:
            return None
        events = await EventRepository(session, self.guid, self.clock).append(
            run.conversation_id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    agent_run_id=run.id,
                    trigger_schedule_id=run.schedule_id,
                    body={
                        **notice_body(notice),
                        'non_replay': True,
                        'delivery': {
                            'recipient': {
                                'account': run.origin_scope.account,
                                'language_code': run.origin_scope.language_code,
                            }
                            if run.origin_scope
                            else {},
                            'action_labels': {'0': {'code': 'label.cancel'}}
                            if options and options.actions
                            else {},
                            'kind': ANCHOR,
                            'agent': run.origin_scope.agent
                            if run.origin_scope
                            else run.agent,
                            'context': {'run': str(run.id)},
                            'options': (
                                options or MessageOptions(urgency='silent')
                            ).model_dump(mode='json'),
                        },
                    },
                ),
            ],
        )
        return events[0].id

    async def _show(
        self,
        run: Run,
        frames: Sequence[RunFrame],
        ending: RunEnding | None = None,
    ) -> int:
        """How many leading frames were written; all of them when they had nowhere to go."""
        if run.origin_scope and run.origin_scope.discussion and ending is None:
            return len(frames)
        stream = self.stream()
        if stream is None or run.origin_channel is None:
            return len(frames)
        # NOTE: progress is a courtesy; a lost frame must never fail the runner's call
        try:
            written = await stream.append(
                str(run.id),
                run.origin_channel,
                frames,
                ending,
            )
        except Exception:
            self.logger.exception('Could not stream events of run %s', run.id)
            return 0
        parent = run.origin_scope.run_id if run.origin_scope is not None else None
        forwarded = [
            RunFrame(event=frame.event, data={**frame.data, 'child_run': str(run.id)})
            for frame in frames[:written]
            if frame.event
            in (
                'attempt',
                'progress',
                'tool',
                'segment',
                'reaction',
                'attachment',
                'delta',
            )
        ]
        if parent is not None and parent != run.id and run.kind == TURN and forwarded:
            try:
                await stream.append(str(parent), run.origin_channel, forwarded)
            except Exception:
                self.logger.exception(
                    'Could not forward progress to parent run %s',
                    parent,
                )
        return written

    def _announce_later(self, run: Run, attempt: Attempt) -> None:
        if run.kind != TURN or (run.origin_scope and run.origin_scope.discussion):
            return
        task = asyncio.create_task(self._delayed_announce(run, attempt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delayed_announce(self, run: Run, attempt: Attempt) -> None:
        try:
            await asyncio.sleep(self.announce_after)
            current = (await self.get(ADMIN, run.id)).run
            if current.status != 'running' or current.attempt != attempt.number:
                return
            await self._announce(run, attempt)
        except Exception:
            self.logger.info('Run %s has no progress message', run.id, exc_info=True)

    async def _queue_controls(self, session: AsyncSession, run: Run) -> None:
        if run.status == 'running':
            return
        if run.conversation_id is not None:
            for event in await EventRepository(
                session,
                self.guid,
                self.clock,
            ).run_notices(run.id):
                await OutboxService(self.database, self.guid, self.clock).revise(
                    session,
                    event.id,
                    options=MessageOptions(),
                    actions_only=True,
                )

    async def _announce(self, run: Run, attempt: Attempt) -> None:
        """Post the message a person replies to in order to steer an agent's run."""
        notifier = self.notifier
        channel, chat = run.origin_channel, run.origin_chat
        # NOTE: only an agent's runs belong to a chat; a script's run has no one to steer it
        if run.origin_scope is None or channel is None or chat is None:
            return
        if notifier is None:
            return
        try:
            async with asyncio.timeout(ANNOUNCE):
                notice = (
                    Notice(
                        code='run_still_running_retry',
                        params={
                            'executor': attempt.executor,
                            'attempt': attempt.number,
                        },
                    )
                    if attempt.number > 1
                    else Notice(
                        code='run_still_running',
                        params={'executor': attempt.executor},
                    )
                )
                text = render_notice(notice, 'en')
                options = MessageOptions(
                    urgency='silent',
                    actions=(
                        ActionButton(
                            label=CANCEL,
                            kind='decision',
                            value=f'/cancel {run.id}',
                            style='danger',
                        ),
                    ),
                )
                event_id = await self._notice(run, notice, options)
                await notifier.notify(channel, chat, text, options, event_id=event_id)
        except Exception:
            # NOTE: an HTTP chat has no message to reply to; its readers follow the stream
            self.logger.info('Run %s has no progress message', run.id, exc_info=True)

    async def _close(self, run: Run, status: RunStatus) -> None:
        """End a runner run's stream as the run ended, or mark a retry when it is queued."""
        # NOTE: a run Huginn answers itself streams as its chat turn, not as a run
        if run.runtime != 'runner':
            return
        match status:
            case 'waiting_for_input':
                pass
            case 'succeeded':
                await self._show(run, [RunFrame(event='done', data={})], 'done')
            case 'cancelled':
                await self._show(
                    run,
                    [RunFrame(event='cancelled', data={})],
                    'cancelled',
                )
            case 'failed':
                message = run.error or 'the run failed'
                frame = RunFrame(event='error', data={'message': message})
                await self._show(run, [frame], 'error')
            case _:
                frame = RunFrame(event='retry', data={'message': run.error or ''})
                await self._show(run, [frame])

    async def _keep(self, run: UUID, owner: str) -> None:
        """Open the stream of a run that has not ended, or keep it open."""
        stream = self.stream()
        if stream is None:
            return
        try:
            await stream.keep(str(run), owner)
        except Exception:
            self.logger.exception('Could not keep the stream of run %s', run)

    async def _rest(
        self,
        attempt: UUID,
        token: str,
        retry_after: timedelta | None,
        error: str | None,
        scope: Literal['executor', 'model'] = 'executor',
    ) -> tuple[timedelta, str]:
        """Cool the attempt's executor; how long its run waits, and the error to keep."""
        now = self.clock.now()
        async with self.database.session() as session:
            route = await RunRepository(session, self.guid).route(attempt, token)
        if route is None:
            return retry_after or COOLDOWN, error or 'rate limited'
        target, order = route
        selection = executor_selection(target)
        executor = selection.executor
        until = now + (retry_after or COOLDOWN)
        await self.cooldowns.cool(
            executor,
            until,
            now,
            model=(selection.model or '') if scope == 'model' else None,
        )
        cooled = await self.cooldowns.cooled(order, now)
        # NOTE: another executor may take it at once; with all resting, the first back
        wait = (
            timedelta(0)
            if any(name not in cooled for name in order)
            else min(cooled.values()) - now
        )
        note = f'{executor} is rate limited until {until:%Y-%m-%d %H:%M:%S} UTC'
        return wait, f'{note}: {error}' if error else note

    def _check(self, scope: RunScope, spec: RunSpec) -> None:
        check_run(self.config, scope, spec.kind, spec.executors)

    async def _plan_end(
        self,
        session: AsyncSession,
        run: Run,
    ) -> tuple[Notice, UUID | None] | None:
        if run.notify == 'none' or run.status == 'cancelled':
            return None
        if run.origin_channel is None or run.origin_chat is None or not self.notifier:
            return None
        if run.status == 'succeeded':
            if run.notify != 'finish':
                return None
            summary = _summary(run.output)
            origin = run.origin_scope
            if (
                origin is not None
                and origin.depth < 5
                and run.kind != TURN
                and run.chat_id is not None
            ):
                try:
                    runner = self.turns()
                    accepted = runner is not None and runner.accepts(origin.agent)
                except Exception as failure:
                    self.logger.warning(
                        'Could not check the agent for run %s',
                        run.id,
                        exc_info=(
                            RuntimeError,
                            RuntimeError(type(failure).__name__),
                            None,
                        ),
                    )
                    accepted = False
                if accepted:
                    output = summary[:12000]
                    if len(summary) > 12000:
                        output += '\n[Truncated; runs get has the rest.]'
                    prompt = (
                        f'Background result, not a user message. Run {run.id} ({run.kind}) succeeded. '
                        'Tell the chat what matters in your own words; do not paste the output verbatim.\n\n'
                        f'{output}'
                    )
                    await TurnRepository(session, self.guid).continuation(
                        run.chat_id,
                        origin.model_copy(
                            update={
                                'depth': origin.depth + 1,
                                'conversation_id': run.conversation_id,
                                'run_id': run.id,
                                'interaction_id': None,
                                'channel': run.origin_channel,
                                'chat': run.origin_chat,
                            },
                        ),
                        prompt,
                        await session.scalar(
                            select(AgentRunRecord.task_id).where(
                                AgentRunRecord.id == run.id,
                            ),
                        ),
                        self.clock.now(),
                    )
                    return None
            notice = (
                Notice(
                    code='run_finished_with_summary',
                    params={'kind': run.kind, 'summary': summary},
                )
                if summary
                else Notice(code='run_finished', params={'kind': run.kind})
            )
        else:
            notice = Notice(code='run_failed', params={'kind': run.kind})
        event = await self._write_notice(
            session,
            run,
            notice,
            MessageOptions(urgency='normal'),
        )
        return notice, event

    async def _tell(
        self,
        run: Run,
        delivery: tuple[Notice, UUID | None] | None,
    ) -> None:
        if run.origin_channel is None or run.origin_chat is None or not self.notifier:
            return
        if run.notify != 'finish' and delivery is None:
            return
        if run.status == 'succeeded':
            artifacts = tuple[ReplyArtifact, ...]()
            try:
                artifacts = await self.artifacts(run.id)
            except Exception:
                self.logger.exception('Could not load artifacts for run %s', run.id)
            for artifact in artifacts:
                try:
                    await self._hand(run, artifact)
                except Exception:
                    self.logger.exception(
                        'Could not send artifact %s for run %s',
                        artifact.blob,
                        run.id,
                    )
        if delivery is None or self.notifier.durable is True:
            return
        notice, event = delivery
        try:
            await self.notifier.notify(
                run.origin_channel,
                run.origin_chat,
                render_notice(notice, 'en'),
                options=MessageOptions(urgency='normal'),
                event_id=event,
            )
        except Exception as failure:
            self.logger.warning(
                'Could not report the end of run %s',
                run.id,
                exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
            )

    async def _hand(self, run: Run, artifact: ReplyArtifact) -> None:
        if (
            self.notifier is None
            or run.origin_channel is None
            or run.origin_chat is None
        ):
            return
        channel, chat = run.origin_channel, run.origin_chat
        event = await OutboxService(self.database, self.guid, self.clock).publish(
            channel,
            chat,
            '',
            artifact=artifact,
            conversation_id=run.conversation_id,
            run_id=run.id,
        )
        try:
            sent = await self.notifier.notify(channel, chat, '', event_id=event)
        except MessageNotSentError:
            sent = None
        if sent is None and self.notifier.durable is not True:
            name = artifact.name or artifact.kind
            notice = artifact_failure_notice(name, artifact.blob, too_large=True)
            text = render_notice(notice, 'en')
            event = await self._notice(run, notice)
            await self.notifier.notify(channel, chat, text, event_id=event)
