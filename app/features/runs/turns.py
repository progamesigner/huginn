import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.runs import (
    DelegatedTurn,
    DelegatedTurnError,
    RunFile,
    RunnerUnavailableError,
    RunOrigin,
    RunSteer,
    TurnDelegateContract,
)
from app.features.blobs.contracts import BlobServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import RunServiceContract
from .cooldowns import ExecutorCooldowns
from .entities import TURN, RunDetail, RunScope, RunSpec
from .exceptions import RunConflictError
from .repositories import RunRepository
from .services import blob_kind

# NOTE: after the last executor's claim window, how long an unclaimed turn still waits
CLAIM_GRACE = timedelta(seconds=15)
# NOTE: how soon a steer given to the outer run reaches the runner's run
STEER_POLL = 2.0


class TurnDelegate(TurnDelegateContract):
    """Queues an agent turn for a runner and waits for its answer.

    The runner gets `{prompt, instructions, session, sessions}` and reports
    `{text, session}`. `sessions` maps each executor to the session its latest turn in
    this chat reported, since one harness cannot resume another's; `session` is the
    first executor's, for runners that serve only one.
    """

    service: Callable[[], RunServiceContract]
    database: DatabaseContract
    guid: GUIDContract
    clock: ClockContract
    cooldowns: ExecutorCooldowns
    logger: Logger
    blobs: Callable[[], BlobServiceContract | None]
    retention: timedelta | None

    def __init__(
        self,
        service: Callable[[], RunServiceContract],
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        cooldowns: ExecutorCooldowns,
        *,
        logger: Logger,
        blobs: Callable[[], BlobServiceContract | None] = lambda: None,
        retention: timedelta | None = None,
    ) -> None:
        self.service = service
        self.database = database
        self.guid = guid
        self.clock = clock
        self.cooldowns = cooldowns
        self.logger = logger.bind(component='runs')
        self.blobs = blobs
        self.retention = retention

    @override
    async def run(
        self,
        origin: RunOrigin,
        executors: Sequence[str],
        prompt: str,
        *,
        instructions: str | None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
        files: Sequence[RunFile] = (),
        guidance: Callable[[], Awaitable[Sequence[RunSteer]]] | None = None,
        on_run: Callable[[UUID], Awaitable[None]] | None = None,
    ) -> DelegatedTurn:
        await self._usable(executors)
        inputs = await self._keep(origin, files)
        creator = f'agent:{origin.agent}'
        sessions = dict[str, str | None]()
        if resume:
            async with self.database.session() as transaction:
                repository = RunRepository(transaction, self.guid)
                for executor in executors:
                    sessions[executor] = await repository.last_session(
                        creator,
                        origin.channel,
                        origin.chat,
                        executor,
                    )

        # NOTE: the executor comes from the agent's config, not from a model
        scope = RunScope(
            creator=creator,
            executors=None,
            channel=origin.channel,
            chat=origin.chat,
        )
        window = timedelta(seconds=claim_timeout_s) * len(executors) + CLAIM_GRACE
        service = self.service()
        run, _ = await service.create(
            scope,
            RunSpec(
                kind=TURN,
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
        if on_run is not None:
            await on_run(run.id)
        try:
            detail = await self._finished(scope, run.id, timeout_s, guidance)
        except asyncio.CancelledError:
            # NOTE: nobody waits for the answer any more, so the runner stops as well
            self.logger.info('Cancelling run %s; its turn was stopped', run.id)
            await asyncio.shield(self._cancel(scope, run.id))
            raise
        done = detail.run
        executor = detail.attempts[-1].executor if detail.attempts else None
        if done.finished_at is None:
            await self._cancel(scope, run.id)
            return DelegatedTurn(text='', ending='timeout', executor=executor)
        if done.status == 'succeeded':
            return DelegatedTurn(
                text=_text(done.output),
                executor=executor,
                artifacts=await service.artifacts(run.id),
            )
        # NOTE: the chat asked for this, so no fallback answers in the runner's place
        if done.status == 'cancelled':
            return DelegatedTurn(text='', ending='cancelled', executor=executor)
        if not detail.attempts:
            raise RunnerUnavailableError(done.error or 'no runner claimed the turn')
        await self._usable(executors)
        raise DelegatedTurnError(done.error or f'the run ended {done.status}')

    async def _finished(
        self,
        scope: RunScope,
        run: UUID,
        timeout_s: int,
        guidance: Callable[[], Awaitable[Sequence[RunSteer]]] | None,
    ) -> RunDetail:
        """The run once it ends or `timeout_s` passes, handed the steers given meanwhile."""
        service = self.service()
        if guidance is None:
            return await service.get(scope, run, wait=timeout_s)
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            left = deadline - asyncio.get_running_loop().time()
            detail = await service.get(scope, run, wait=max(0.0, min(STEER_POLL, left)))
            if detail.run.finished_at is not None or left <= 0:
                return detail
            for steer in await guidance():
                try:
                    await service.steer(scope, run, steer.text, steer.account)
                except RunConflictError:
                    return await service.get(scope, run)

    async def _cancel(self, scope: RunScope, run: UUID) -> None:
        try:
            await self.service().cancel(scope, run)
        except RunConflictError:
            self.logger.info('Run %s ended before it could be cancelled', run)

    async def _keep(
        self,
        origin: RunOrigin,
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
