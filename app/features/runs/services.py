import asyncio
import base64
import binascii
import hmac
import json
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import timedelta
from typing import Literal, override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    MessageOptions,
    ReplyArtifact,
)
from app.contracts.runs import (
    ANCHOR,
    RunEnding,
    RunFrame,
    RunStreamContract,
    ScheduledTurnContract,
)
from app.core.config.registry import HuginnConfig
from app.features.blobs.config import BLOBS
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.entities import Blob, BlobKind
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.interactions.contracts import InteractionServiceContract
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

LEASE = timedelta(seconds=90)
# NOTE: how long an executor rests when its runner says rate limited but not for how long
COOLDOWN = timedelta(minutes=5)
# NOTE: a missed NOTIFY or a run whose not_before just passed waits at most this long
POLL = 5.0
# NOTE: channel operations must not hold a run API call indefinitely
ANNOUNCE = 5.0
CANCEL = 'Cancel'
PROGRESS_DELAY = 30.0


class Wakeup:
    event: asyncio.Event

    def __init__(self) -> None:
        self.event = asyncio.Event()

    def current(self) -> asyncio.Event:
        return self.event

    def fire(self) -> None:
        self.event.set()
        self.event = asyncio.Event()


class Signals:
    queued: Wakeup
    finished: Wakeup

    def __init__(self) -> None:
        self.queued = Wakeup()
        self.finished = Wakeup()


def _encode_cursor(id: UUID) -> str:
    return base64.urlsafe_b64encode(id.bytes).decode().rstrip('=')


def _decode_cursor(cursor: str) -> UUID:
    try:
        return UUID(bytes=base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as error:
        raise InvalidRunError(
            f'cursor {cursor!r} is not one this API gave out',
        ) from error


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
    executors: Sequence[str],
) -> None:
    if not kind.strip():
        raise InvalidRunError('a run needs a kind')
    if not executors:
        raise InvalidRunError('a run needs at least one executor')
    served = {
        executor
        for runner in config.section(RUNNERS).root.values()
        for executor in runner.executors
    }
    for executor in executors:
        if EXECUTOR.fullmatch(executor) is None:
            raise InvalidRunError(f'{executor!r} is not an executor name')
        if scope.executors is not None and executor not in scope.executors:
            raise ForbiddenExecutorError(
                f'{scope.creator} may not queue runs for {executor!r}',
            )
        # NOTE: refused now, rather than left queued until it expires unclaimed
        if executor not in served:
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
    ) -> None:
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

    async def _wake(self, runner: ScheduledTurnContract, run: Run) -> None:
        origin = run.origin_scope
        if origin is None or run.origin_channel is None or run.origin_chat is None:
            return
        output = _summary(run.output)
        if len(output) > 12000:
            output = output[:12000] + '\n[Truncated; runs get has the rest.]'
        prompt = (
            f'Background result, not a user message. Run {run.id} ({run.kind}) succeeded. '
            'Tell the chat what matters in your own words; do not paste the output verbatim.\n\n'
            f'{output}'
        )
        ran = False
        try:
            ran = await runner.run(
                origin.agent,
                run.origin_channel,
                run.origin_chat,
                prompt,
                origin.model_copy(update={'depth': origin.depth + 1}),
            )
        except Exception:
            self.logger.exception('Could not wake agent for run %s', run.id)
        finally:
            if not ran and self.notifier is not None:
                summary = _summary(run.output)
                text = f'Run {run.kind} finished' + (
                    f':\n\n{summary}' if summary else '.'
                )
                try:
                    await asyncio.shield(
                        self.notifier.notify(run.origin_channel, run.origin_chat, text),
                    )
                except Exception:
                    self.logger.exception('Could not report the end of run %s', run.id)

    @override
    async def create(self, scope: RunScope, spec: RunSpec) -> tuple[Run, bool]:
        self._check(scope, spec)
        names = await self._readable(scope, spec.inputs)
        now = self.clock.now()
        expires_at = None
        if spec.expires_after is not None:
            expires_at = (spec.not_before or now) + spec.expires_after
        async with self.database.transaction() as transaction:
            run, created = await RunRepository(transaction, self.guid).create(
                spec,
                scope.creator,
                expires_at,
                now,
            )
        if created and (blobs := self.blobs()) is not None:
            for blob, name in names.items():
                await blobs.grant(blob, _owner(run.id), filename=name)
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
        before = None if cursor is None else _decode_cursor(cursor)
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
            next_cursor=None if last is None else _encode_cursor(last),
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
        stream = self.stream()
        if stream is None or run.origin_channel is None:
            return ()
        return await stream.recent(str(id), run.origin_channel, limit)

    @override
    async def cancel(self, scope: RunScope, id: UUID) -> Run:
        async with self.database.transaction() as transaction:
            run = await RunRepository(
                transaction,
                self.guid,
                self.interactions(),
            ).cancel(
                scope,
                id,
                self.clock.now(),
            )
        if run is None:
            raise RunNotFoundError(f'run {id} does not exist')
        # NOTE: a running run ends when its runner reports, which closes the stream then
        if run.finished_at is not None:
            await self._close(run, run.status)
        return run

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
    ) -> ClaimedAttempt | None:
        allowed = set(self.config.section(RUNNERS).root[runner].executors)
        if not executors or not set(executors) <= allowed:
            raise ForbiddenExecutorError(
                f'runner {runner!r} may only claim for {sorted(allowed)}',
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            woken = self.signals.queued.current()
            now = self.clock.now()
            cooled = await self.cooldowns.cooled(self.served(), now)
            usable = [executor for executor in executors if executor not in cooled]
            claimed = None
            if usable:
                async with self.database.transaction() as transaction:
                    claimed = await RunRepository(transaction, self.guid).claim(
                        runner,
                        usable,
                        now,
                        LEASE,
                        cooled,
                    )
            remaining = deadline - loop.time()
            if claimed is not None:
                claimed = claimed.model_copy(
                    update={
                        'run': claimed.run.model_copy(
                            update={'inputs': await self._inputs(claimed.run.id)},
                        ),
                    },
                )
                attempt = claimed.attempt
                await self._show(
                    claimed.run,
                    [
                        RunFrame(
                            event='attempt',
                            data={
                                'number': attempt.number,
                                'executor': attempt.executor,
                                'runner': attempt.runner,
                            },
                        ),
                    ],
                )
                self._announce_later(claimed.run, attempt)
                return claimed
            if remaining <= 0:
                return None
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), min(remaining, POLL))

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
        shown = await self._show(
            run,
            [
                RunFrame(
                    event=event.event,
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
        # NOTE: unwritten events stay unaccepted, so the runner sends them again
        if not shown:
            return Published(accepted=last)
        await self.sequence.advance(attempt, fresh[shown - 1].seq)
        return Published(accepted=fresh[shown - 1].seq)

    async def _inputs(self, run: UUID) -> tuple[RunInput, ...]:
        blobs = self.blobs()
        if blobs is None:
            return ()
        inputs = list[RunInput]()
        for grant in await blobs.granted_to(_owner(run)):
            found = await blobs.head(grant.blob_id)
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
    ) -> Steer:
        async with self.database.transaction() as transaction:
            steer = await RunRepository(transaction, self.guid).steer(
                scope,
                id,
                text,
                account,
                self.clock.now(),
            )
        if steer is None:
            raise RunNotFoundError(f'run {id} does not exist')
        return steer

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
                self.clock.now(),
                LEASE,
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
    ) -> Outcome:
        if status == 'failed' and reason == 'rate_limited':
            retry_after, error = await self._rest(attempt, token, retry_after, error)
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
            )
        if reported is None:
            raise RunNotFoundError(f'attempt {attempt} is not held with this token')
        outcome, ended, run = reported
        if run is not None:
            await self._close(run, outcome.run)
        if ended is not None:
            await self._tell(ended)
        return outcome

    @override
    async def sweep(self) -> None:
        async with self.database.transaction() as transaction:
            repository = RunRepository(transaction, self.guid, self.interactions())
            ended, requeued = await repository.sweep(self.clock.now())
            unended = await repository.unended_streams()
        # NOTE: the database says which runs go on, so their streams live as long as they do
        for run, owner in unended:
            await self._keep(run, owner)
        for run in ended:
            await self._close(run, run.status)
            await self._tell(run)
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
        await self.notifier.notify(run.origin_channel, run.origin_chat, text)

    async def _show(
        self,
        run: Run,
        frames: Sequence[RunFrame],
        ending: RunEnding | None = None,
    ) -> int:
        """How many leading frames were written; all of them when they had nowhere to go."""
        stream = self.stream()
        if stream is None or run.origin_channel is None:
            return len(frames)
        # NOTE: progress is a courtesy; a lost frame must never fail the runner's call
        try:
            return await stream.append(str(run.id), run.origin_channel, frames, ending)
        except Exception:
            self.logger.exception('Could not stream events of run %s', run.id)
            return 0

    def _announce_later(self, run: Run, attempt: Attempt) -> None:
        if run.kind != TURN:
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

    async def _clear_actions(self, run: Run) -> None:
        notifier, anchors = self.notifier, self.anchors()
        channel, chat = run.origin_channel, run.origin_chat
        if notifier is None or anchors is None or channel is None or chat is None:
            return
        try:
            async with asyncio.timeout(ANNOUNCE):
                messages = await anchors.messages(
                    channel,
                    chat,
                    ANCHOR,
                    {'run': str(run.id)},
                )
                for message in messages:
                    await notifier.set_actions(channel, chat, message, ())
        except Exception:
            self.logger.exception('Could not remove controls of run %s', run.id)

    async def _announce(self, run: Run, attempt: Attempt) -> None:
        """Post the message a person replies to in order to steer an agent's run."""
        notifier, anchors = self.notifier, self.anchors()
        channel, chat = run.origin_channel, run.origin_chat
        # NOTE: only an agent's runs belong to a chat; a script's run has no one to steer it
        if run.origin_scope is None or channel is None or chat is None:
            return
        if notifier is None or anchors is None:
            return
        again = f' (attempt {attempt.number})' if attempt.number > 1 else ''
        try:
            async with asyncio.timeout(ANNOUNCE):
                sent = await notifier.notify(
                    channel,
                    chat,
                    f'⏳ Still working on {attempt.executor}{again}. Reply to steer.',
                    MessageOptions(
                        urgency='silent',
                        # NOTE: a press arrives as this command, so it cancels this run only
                        actions=(
                            ActionButton(
                                label=CANCEL,
                                kind='decision',
                                value=f'/cancel {run.id}',
                                style='danger',
                            ),
                        ),
                    ),
                )
                if sent is not None and sent.external_id:
                    await anchors.record(
                        channel,
                        chat,
                        sent.external_id,
                        ANCHOR,
                        agent=run.origin_scope.agent,
                        context={'run': str(run.id)},
                    )
                    current = (await self.get(ADMIN, run.id)).run
                    if current.status != 'running' or current.attempt != attempt.number:
                        await notifier.set_actions(channel, chat, sent.external_id, ())
        except Exception:
            # NOTE: an HTTP chat has no message to reply to; its readers follow the stream
            self.logger.info('Run %s has no progress message', run.id, exc_info=True)

    async def _close(self, run: Run, status: RunStatus) -> None:
        """End a runner run's stream as the run ended, or mark a retry when it is queued."""
        # NOTE: a run Huginn answers itself streams as its chat turn, not as a run
        if run.runtime != 'runner':
            return
        if status in {'succeeded', 'failed', 'cancelled'}:
            await self._clear_actions(run)
        match status:
            case 'waiting_for_input':
                await self._clear_actions(run)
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

    def served(self) -> set[str]:
        return {
            executor
            for runner in self.config.section(RUNNERS).root.values()
            for executor in runner.executors
        }

    async def _rest(
        self,
        attempt: UUID,
        token: str,
        retry_after: timedelta | None,
        error: str | None,
    ) -> tuple[timedelta, str]:
        """Cool the attempt's executor; how long its run waits, and the error to keep."""
        now = self.clock.now()
        async with self.database.session() as session:
            route = await RunRepository(session, self.guid).route(attempt, token)
        if route is None:
            return retry_after or COOLDOWN, error or 'rate limited'
        executor, order = route
        until = now + (retry_after or COOLDOWN)
        await self.cooldowns.cool(executor, until, now)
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

    async def _tell(self, run: Run) -> None:
        if run.notify == 'none' or run.status == 'cancelled':
            return
        if run.status == 'succeeded' and run.notify != 'finish':
            return
        if run.origin_channel is None or run.origin_chat is None or not self.notifier:
            return
        if run.status == 'succeeded':
            summary = _summary(run.output)
            text = f'Run {run.kind} finished' + (f':\n\n{summary}' if summary else '.')
        else:
            reason = ' '.join((run.error or 'no reason given').splitlines())
            text = f'Run {run.kind} failed: {reason}'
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
        # NOTE: the run's end is already recorded; a lost message must not undo it
        try:
            if (
                run.status == 'succeeded'
                and run.origin_scope is not None
                and run.kind != TURN
            ):
                runner = self.turns()
                if (
                    runner is not None
                    and run.origin_scope.depth < 5
                    and runner.accepts(run.origin_scope.agent)
                ):
                    task = asyncio.create_task(self._wake(runner, run))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                    return
            await self.notifier.notify(run.origin_channel, run.origin_chat, text)
        except Exception:
            self.logger.exception('Could not report the end of run %s', run.id)

    async def _hand(self, run: Run, artifact: ReplyArtifact) -> None:
        if (
            self.notifier is None
            or run.origin_channel is None
            or run.origin_chat is None
        ):
            return
        channel, chat = run.origin_channel, run.origin_chat
        if not await self.notifier.send_artifact(channel, chat, artifact):
            name = artifact.name or artifact.kind
            await self.notifier.notify(
                channel,
                chat,
                f'{name} is too large to send here; it is at /v1/blobs/{artifact.blob}.',
            )
