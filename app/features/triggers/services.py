import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta

from app.contracts.channels import ChannelNotifierContract, MessageOptions
from app.contracts.runs import RUN_CHANNEL, LocalRunsContract
from app.core.channels import conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.core.watching import stop_when
from app.features.agents.contracts import RunGuidance, TurnServiceContract, guided
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.identities.contracts import IdentityResolutionServiceContract
from lib.database import DatabaseContract
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock
from lib.temporal import ClockContract

from .config import TRIGGERS
from .reply import TriggerReply
from .repositories.deliveries import ClaimedDelivery, DeliveryRepository

# NOTE: lease protects in-flight work across replicas while keeping DB transactions brief
DELIVERY_LEASE = timedelta(minutes=5)
_CONV_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_ATTEMPTS = 60
_LOCK_WAIT_INTERVAL = 1.0
# NOTE: how often a running turn looks for its run being cancelled
WATCH_INTERVAL = 2.0
# NOTE: a missed NOTIFY, a retry or a lease that just lapsed waits at most this long
POLL = 2.0


class TriggerWorker:
    task: asyncio.Task[None] | None
    queued: asyncio.Event

    def __init__(
        self,
        enabled: Callable[[], bool],
        database: Callable[[], DatabaseContract],
        turns: Callable[[], TurnServiceContract],
        notifier: Callable[[], ChannelNotifierContract],
        runs: Callable[[], LocalRunsContract],
        clock: ClockContract,
        logger: Logger,
        *,
        config: Callable[[], HuginnConfig | None] = lambda: None,
        redis: Callable[[], RedisContract | None] = lambda: None,
        identities: Callable[[], IdentityResolutionServiceContract | None] = (
            lambda: None
        ),
        lease: timedelta = DELIVERY_LEASE,
        watch: float = WATCH_INTERVAL,
    ) -> None:
        self.enabled = enabled
        self.database = database
        self.turns = turns
        self.notifier = notifier
        self.runs = runs
        self.clock = clock
        self.logger = logger
        self.config = config
        self.redis = redis
        self.identities = identities
        self.watch = watch
        self.lease = lease
        self.task = None
        self.queued = asyncio.Event()

    async def start(self) -> None:
        if self.enabled():
            self.task = asyncio.create_task(self._run())

    async def dispose(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _run(self) -> None:
        listener = asyncio.create_task(self._listen())
        try:
            while True:
                self.queued.clear()
                try:
                    if await self.process():
                        continue
                except Exception:
                    self.logger.exception(
                        'Trigger worker could not process the delivery queue',
                    )
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.queued.wait(), POLL)
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def _listen(self) -> None:
        while True:
            try:
                async with self.database().listen(RUN_CHANNEL) as listener:
                    # NOTE: notifications sent while disconnected are gone; look once
                    self.queued.set()
                    while not listener.closed:
                        if 'queued' in await listener.wait(POLL):
                            self.queued.set()
            except Exception:
                self.logger.exception('Trigger listener lost its connection; retrying')
            await asyncio.sleep(POLL)

    async def _renew_loop(self, claimed: ClaimedDelivery) -> None:
        interval = max(self.lease.total_seconds() / 2.0, 1.0)
        while True:
            await asyncio.sleep(interval)
            await self._renew(claimed)

    async def _renew(self, claimed: ClaimedDelivery) -> None:
        async with self.database().transaction() as session:
            await DeliveryRepository(session).renew_lease(
                claimed.id,
                self.lease,
                self.clock,
            )

    async def process(self) -> bool:
        async with self.database().transaction() as session:
            # NOTE: connects first, so that waiting for it takes nothing off the lease
            await session.connection()
            claimed = await DeliveryRepository(session).claim_due(
                self.clock.now(),
                self.lease,
            )
        if claimed is None:
            return False

        # NOTE: run the LLM turn or outbound notify completely outside any DB transaction
        renewer = asyncio.create_task(self._renew_loop(claimed))
        try:
            if claimed.answer is None:
                async with self.database().transaction() as session:
                    recovered = await DeliveryRepository(session).recover_answer(
                        claimed.id,
                        self.clock.now(),
                    )
                answer = (
                    recovered if recovered is not None else await self._watched(claimed)
                )
                if answer is None:
                    return True
                async with self.database().transaction() as session:
                    now = self.clock.now()
                    await DeliveryRepository(session).record_answer(
                        claimed.id,
                        claimed.failures,
                        answer,
                        now,
                        now,
                    )
            else:
                sent = await self.notifier().notify(
                    claimed.channel,
                    claimed.chat,
                    claimed.answer,
                    options=MessageOptions(urgency='normal'),
                    event_id=claimed.event_id,
                )
                async with self.database().transaction() as session:
                    await DeliveryRepository(session).mark_notified(
                        claimed.id,
                        self.clock.now(),
                        sent.external_id if sent is not None else None,
                    )
        except Exception:
            failures = claimed.failures + 1
            async with self.database().transaction() as session:
                await DeliveryRepository(session).record_failure(
                    claimed.id,
                    failures,
                    self.clock.now(),
                )
            self.logger.exception(
                'Trigger %s delivery %s failed (attempt %d)',
                claimed.trigger_name,
                claimed.delivery,
                failures,
            )
        finally:
            renewer.cancel()
            with suppress(asyncio.CancelledError):
                await renewer
        return True

    async def _watched(self, claimed: ClaimedDelivery) -> str | None:
        """The turn's answer, or None once its run was cancelled and the turn stopped."""
        runs = self.runs()
        with guided(RunGuidance(runs, claimed.id)):
            turn = asyncio.create_task(self._answer(claimed))
        stopped = await stop_when(
            turn,
            lambda: runs.cancelled(claimed.id),
            self.watch,
            logger=self.logger,
            woken=runs.stopping,
        )
        if not stopped:
            return turn.result()
        self.logger.info('Stopped the turn of cancelled run %s', claimed.id)
        await runs.finish(claimed.id, 'cancelled')
        return None

    async def _resolve_prompt(self, claimed: ClaimedDelivery) -> TurnPrompt:
        account = None
        handle = None
        display_name = None
        memory_scope = None
        bindings = tuple[tuple[str, str, str], ...]()
        exclusive = tuple[tuple[str, str], ...]()
        cfg = self.config()
        identities = self.identities()
        trigger = (
            None
            if cfg is None
            else cfg.section(TRIGGERS).root.get(claimed.trigger_name)
        )
        user = None
        if identities is not None and trigger is not None and trigger.as_handle:
            user = await identities.find_by_handle(trigger.as_handle)
        elif claimed.account is not None:
            # NOTE: a callback answers for the person whose agent handed it out
            user = await IdentityResolutionServiceContract.current_user(
                identities,
                str(claimed.account),
            )
        if user is not None:
            account = str(user.id)
            handle = user.handle
            display_name = user.display_name
            memory_scope = user.memory_scope
            bindings = user.bindings
            exclusive = user.exclusive_bindings
        return TurnPrompt(
            source='trigger',
            actor=f'trigger:{claimed.trigger_name}',
            text=claimed.prompt,
            account=account,
            handle=handle,
            display_name=display_name,
            memory_scope=memory_scope,
            bindings=bindings,
            exclusive_bindings=exclusive,
        )

    async def _answer(self, claimed: ClaimedDelivery) -> str:
        reply = TriggerReply()
        if claimed.session_mode == 'shared':
            channel, chat = claimed.channel, claimed.chat
        else:
            channel, chat = f'trigger:{claimed.trigger_name}', str(claimed.delivery)
        prompt = await self._resolve_prompt(claimed)
        request = TurnRequest(
            channel=channel,
            chat=chat,
            agent_run_id=claimed.id if claimed.session_mode == 'shared' else None,
            agent_run_attempt=claimed.failures
            if claimed.session_mode == 'shared'
            else None,
            parent_run_id=claimed.id if claimed.session_mode != 'shared' else None,
            policy=RoutingPolicy(agent=claimed.agent),
            prompts=(prompt,),
            denied_tools=frozenset(claimed.denied_tools),
            participants=claimed.participants,
            thread_key=claimed.thread_key if claimed.session_mode == 'shared' else '',
        )
        redis = self.redis()
        if claimed.session_mode == 'shared' and redis is not None:
            lock = RedisLock(
                redis,
                conversation_lock_key(channel, chat, claimed.thread_key),
                ttl=_CONV_LOCK_TTL,
                logger=self.logger,
            )
            acquired = False
            for _ in range(_LOCK_WAIT_ATTEMPTS):
                if await lock.acquire():
                    acquired = True
                    break
                await asyncio.sleep(_LOCK_WAIT_INTERVAL)
            if not acquired:
                raise TimeoutError(
                    f'conversation {channel}:{chat} stayed busy for trigger '
                    f'{claimed.trigger_name}',
                )
            try:
                async with lock.renew():
                    await self.turns().handle(request, reply)
            finally:
                await lock.release()
        else:
            with (
                guided(None)
                if claimed.session_mode != 'shared'
                else guided(RunGuidance(self.runs(), claimed.id))
            ):
                await self.turns().handle(request, reply)
        return ''.join(reply.fragments).strip() or 'Trigger event processed.'
