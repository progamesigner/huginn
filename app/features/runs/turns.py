import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.runs import (
    DelegatedTurn,
    DelegatedTurnError,
    ExecutorTarget,
    RunClaim,
    RunFile,
    RunnerUnavailableError,
    RunOrigin,
    RunSteer,
    TurnDelegateContract,
)
from app.core.executors import executor_selection
from app.features.blobs.contracts import BlobServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import RunServiceContract
from .cooldowns import ExecutorCooldowns
from .entities import TURN, RunDetail, RunScope, RunSpec
from .exceptions import RunConflictError
from .repositories.background import CHATS
from .services import blob_kind
from .sources.sqlalchemy import AgentRunRecord

# NOTE: after the last executor's claim window, how long an unclaimed turn still waits
CLAIM_GRACE = timedelta(seconds=15)
# NOTE: how soon a steer given to the outer run reaches the runner's run
STEER_POLL = 2.0


class TurnDelegate(TurnDelegateContract):
    """Queues an agent turn for a runner and waits for its answer.

    The runner gets `{prompt, instructions, session, sessions}` and reports
    `{text, session}`. `sessions` maps each executor to the session its latest run in
    the chat's workspace reported, since one harness cannot resume another's; `session`
    is the first executor's, for runners that serve only one. Both are read when a
    runner claims the turn, after the chat's previous run has ended.
    """

    service: Callable[[], RunServiceContract]
    database: DatabaseContract
    guid: GUIDContract
    clock: ClockContract
    cooldowns: ExecutorCooldowns
    logger: Logger
    blobs: Callable[[], BlobServiceContract | None]
    retention: timedelta | None
    joined: set[RunClaim]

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
        # NOTE: a later executor in the chain must not be handed the run that just failed
        self.joined = set[RunClaim]()

    @override
    async def run(
        self,
        origin: RunOrigin,
        executors: Sequence[ExecutorTarget],
        prompt: str,
        *,
        instructions: str | None,
        history: str = '',
        first_seq: int | None = None,
        summary_seq: int | None = None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
        files: Sequence[RunFile] = (),
        guidance: Callable[[], Awaitable[Sequence[RunSteer]]] | None = None,
        on_run: Callable[[UUID], Awaitable[None]] | None = None,
        isolated: bool = False,
        group: bool = False,
    ) -> DelegatedTurn:
        creator = f'agent:{origin.agent}'

        # NOTE: the executor comes from the agent's config, not from a model
        scope = RunScope(
            creator=creator,
            executors=None,
            channel=origin.channel,
            chat=origin.chat,
        )
        service = self.service()
        run = None
        claim = origin.run_claim
        if claim is not None and claim.begun and claim not in self.joined:
            self.joined.add(claim)
            async with self.database.session() as session:
                run = await session.get(AgentRunRecord, claim.begun)
        if run is not None:
            timeout_s -= int((self.clock.now() - run.created_at).total_seconds())
        else:
            await self._usable(executors)
            inputs = await self._keep(origin, files)
            window = timedelta(seconds=claim_timeout_s) * len(executors) + CLAIM_GRACE
            run, _ = await service.create(
                scope,
                RunSpec(
                    kind=TURN,
                    executors=tuple(executors),
                    payload={
                        'prompt': '\n\n'.join(filter(None, (history, prompt))),
                        'input': prompt,
                        'history': history,
                        'first_seq': first_seq,
                        'summary_seq': summary_seq,
                        **({'group': True} if group else {}),
                        'instructions': instructions,
                        'session': None,
                        'sessions': dict.fromkeys(
                            executor_selection(value).executor for value in executors
                        ),
                    },
                    timeout_s=timeout_s,
                    claim_timeout_s=claim_timeout_s,
                    inputs=inputs,
                    session_mode='isolated' if isolated else 'shared',
                    resumes=resume and not isolated,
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
            # NOTE: another worker takes over a chat turn that still runs, and waits instead
            if not await asyncio.shield(self._continues(origin)):
                self.logger.info('Cancelling run %s; its turn was stopped', run.id)
                await asyncio.shield(self._cancel(scope, run.id))
            raise
        gave_up = detail.run.finished_at is None
        if gave_up:
            await self._cancel(scope, run.id)
            # NOTE: it may have ended just as the turn gave up, and then its own ending stands
            detail = await service.get(scope, run.id)
        done = detail.run
        executor = detail.attempts[-1].executor if detail.attempts else None
        if gave_up and done.status != 'succeeded':
            return DelegatedTurn(text='', ending='timeout', executor=executor)
        if done.status == 'succeeded':
            if origin.discussion and not (
                isinstance(done.output, str)
                or (
                    isinstance(done.output, dict)
                    and isinstance(done.output.get('text'), str)
                )
            ):
                raise DelegatedTurnError('Discussion runner did not return text')
            return DelegatedTurn(
                text=_text(done.output),
                executor=executor,
                model=model
                if isinstance(done.output, dict)
                and isinstance(model := done.output.get('model'), str)
                else detail.attempts[-1].model
                if detail.attempts
                else None,
                run_id=done.id,
                attempt=detail.attempts[-1].number if detail.attempts else None,
                external_session_id=external
                if isinstance(done.output, dict)
                and isinstance(external := done.output.get('session'), str)
                else None,
                artifacts=await service.artifacts(run.id),
            )
        # NOTE: the chat asked for this, so no fallback answers in the runner's place
        if done.status == 'cancelled':
            return DelegatedTurn(text='', ending='cancelled', executor=executor)
        if not detail.attempts:
            raise RunnerUnavailableError(done.error or 'no runner claimed the turn')
        await self._usable(done.executors)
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
                    await service.steer(
                        scope,
                        run,
                        steer.text,
                        steer.account,
                        forwarded=True,
                    )
                except RunConflictError:
                    return await service.get(scope, run)

    async def _continues(self, origin: RunOrigin) -> bool:
        if origin.run_claim is None or origin.discussion:
            return False
        async with self.database.session() as session:
            turn = await session.get(AgentRunRecord, origin.run_claim.run)
        return (
            turn is not None
            and turn.status == 'running'
            and turn.created_by.startswith(CHATS)
        )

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

    async def _usable(self, executors: Sequence[ExecutorTarget]) -> None:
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
