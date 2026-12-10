import json
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    MessageOptions,
)
from app.contracts.jobs import (
    ANCHOR,
    DelegatedTurn,
    DelegatedTurnError,
    JobOrigin,
    RunFile,
    RunnerUnavailableError,
    TurnDelegateContract,
)
from app.features.blobs.contracts import BlobServiceContract
from app.features.conversations.contracts import ConversationAnchorServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import JobServiceContract
from .cooldowns import ExecutorCooldowns
from .entities import JobScope, JobSpec
from .repositories import JobRepository
from .services import blob_kind

KIND = 'turn'
STOPPED = 'Stopped as asked.'
PROGRESS = (
    'Working on it. Reply to this message to add guidance, or send /cancel to stop.'
)
CANCEL = 'Cancel'
# NOTE: after the last executor's claim window, how long an unclaimed turn still waits
CLAIM_GRACE = timedelta(seconds=15)


class TurnDelegate(TurnDelegateContract):
    """Queues an agent turn for a runner and waits for its answer.

    The runner gets `{prompt, instructions, session, sessions}` and reports
    `{text, session}`. `sessions` maps each executor to the session its latest turn in
    this chat reported, since one harness cannot resume another's; `session` is the
    first executor's, for runners that serve only one.
    """

    service: Callable[[], JobServiceContract]
    database: DatabaseContract
    guid: GUIDContract
    clock: ClockContract
    cooldowns: ExecutorCooldowns
    logger: Logger
    notifier: Callable[[], ChannelNotifierContract | None]
    anchors: Callable[[], ConversationAnchorServiceContract | None]
    blobs: Callable[[], BlobServiceContract | None]
    retention: timedelta | None

    def __init__(
        self,
        service: Callable[[], JobServiceContract],
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        cooldowns: ExecutorCooldowns,
        *,
        logger: Logger,
        notifier: Callable[[], ChannelNotifierContract | None] = lambda: None,
        anchors: Callable[[], ConversationAnchorServiceContract | None] = lambda: None,
        blobs: Callable[[], BlobServiceContract | None] = lambda: None,
        retention: timedelta | None = None,
    ) -> None:
        self.service = service
        self.database = database
        self.guid = guid
        self.clock = clock
        self.cooldowns = cooldowns
        self.logger = logger.bind(component='jobs')
        self.notifier = notifier
        self.anchors = anchors
        self.blobs = blobs
        self.retention = retention

    @override
    async def run(
        self,
        origin: JobOrigin,
        executors: Sequence[str],
        prompt: str,
        *,
        instructions: str | None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
        files: Sequence[RunFile] = (),
    ) -> DelegatedTurn:
        await self._usable(executors)
        inputs = await self._keep(origin, files)
        creator = f'agent:{origin.agent}'
        sessions = dict[str, str | None]()
        if resume:
            async with self.database.session() as transaction:
                repository = JobRepository(transaction, self.guid)
                for executor in executors:
                    sessions[executor] = await repository.last_session(
                        creator,
                        origin.channel,
                        origin.chat,
                        executor,
                    )

        # NOTE: the executor comes from the agent's config, not from a model
        scope = JobScope(
            creator=creator,
            executors=None,
            channel=origin.channel,
            chat=origin.chat,
        )
        window = timedelta(seconds=claim_timeout_s) * len(executors) + CLAIM_GRACE
        service = self.service()
        job, _ = await service.create(
            scope,
            JobSpec(
                kind=KIND,
                executors=tuple(executors),
                payload={
                    'prompt': prompt,
                    'instructions': instructions,
                    'session': sessions.get(executors[0]),
                    'sessions': {name: sessions.get(name) for name in executors},
                },
                timeout_s=timeout_s,
                claim_timeout_s=claim_timeout_s,
                inputs=inputs,
                # NOTE: one try per executor, so a rate-limited one hands on to the next
                max_attempts=len(executors),
                expires_after=min(timedelta(seconds=timeout_s), window),
                origin=(origin.channel, origin.chat),
                origin_scope=origin,
                # NOTE: the answer is the reply itself; a second message would repeat it
                notify='none',
            ),
        )
        await self._announce(origin, job.id)
        detail = await service.get(scope, job.id, wait=timeout_s)
        done = detail.run
        executor = detail.attempts[-1].executor if detail.attempts else None
        if done.finished_at is None:
            await service.cancel(scope, job.id)
            return DelegatedTurn(text='', completed=False, executor=executor)
        if done.status == 'succeeded':
            return DelegatedTurn(text=_text(done.output), executor=executor)
        # NOTE: the chat asked for this, so no fallback answers in the runner's place
        if done.status == 'cancelled':
            return DelegatedTurn(text=STOPPED, executor=executor)
        if not detail.attempts:
            raise RunnerUnavailableError(done.error or 'no runner claimed the turn')
        await self._usable(executors)
        raise DelegatedTurnError(done.error or f'the job ended {done.status}')

    async def _keep(
        self,
        origin: JobOrigin,
        files: Sequence[RunFile],
    ) -> tuple[UUID, ...]:
        """Store the chat's files where the run may read them, as the chat's own."""
        blobs = self.blobs()
        if not files or blobs is None:
            return ()
        kept = list[UUID]()
        for file in files:
            blob = await blobs.save(
                file.mime,
                file.data,
                kind=blob_kind(file.mime),
                filename=file.name,
                ttl=self.retention,
            )
            await blobs.grant(blob.id, origin.channel, filename=file.name)
            kept.append(blob.id)
        return tuple(kept)

    async def _announce(self, origin: JobOrigin, run: UUID) -> None:
        """Post the message a person replies to in order to steer the run."""
        notifier, anchors = self.notifier(), self.anchors()
        if notifier is None or anchors is None:
            return
        try:
            sent = await notifier.notify(
                origin.channel,
                origin.chat,
                PROGRESS,
                MessageOptions(
                    urgency='silent',
                    # NOTE: a press arrives as this command, so it cancels this run only
                    actions=(
                        ActionButton(
                            label=CANCEL,
                            kind='decision',
                            value=f'/cancel {run}',
                            style='danger',
                        ),
                    ),
                ),
            )
            if sent is not None and sent.external_id:
                await anchors.record(
                    origin.channel,
                    origin.chat,
                    sent.external_id,
                    ANCHOR,
                    agent=origin.agent,
                    context={'run': str(run)},
                )
        except Exception:
            # NOTE: an HTTP chat has no message to reply to; its readers follow the stream
            self.logger.info('Run %s has no progress message', run, exc_info=True)

    async def _usable(self, executors: Sequence[str]) -> None:
        cooled = await self.cooldowns.cooled(executors, self.clock.now())
        if cooled and all(name in cooled for name in executors):
            raise RunnerUnavailableError(
                'every executor is rate limited',
                min(cooled.values()),
            )


def _text(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict) and isinstance(text := output.get('text'), str):
        return text
    return '' if output is None else json.dumps(output, ensure_ascii=False)
