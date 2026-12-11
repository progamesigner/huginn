import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import timedelta
from uuid import UUID

from app.contracts.channels import ChannelNotifierContract
from app.contracts.runs import RUN_CHANNEL
from app.core.channels import conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TurnServiceContract, guided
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


class _Steers:
    """The steers sent to a run, read by its turn before each model call."""

    def __init__(
        self,
        database: DatabaseContract,
        clock: ClockContract,
        run: UUID,
    ) -> None:
        self.database = database
        self.clock = clock
        self.run = run

    async def take(self) -> Sequence[str]:
        async with self.database.transaction() as session:
            return await DeliveryRepository(session).take_steers(
                self.run,
                self.clock.now(),
            )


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
            async with self.database().transaction() as session:
                await DeliveryRepository(session).renew_lease(
                    claimed.id,
                    self.clock.now() + self.lease,
                )

    async def process(self) -> bool:
        async with self.database().transaction() as session:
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
                answer = await self._watched(claimed)
                if answer is None:
                    return True
                async with self.database().transaction() as session:
                    await DeliveryRepository(session).record_answer(
                        claimed.id,
                        answer,
                        self.clock.now(),
                    )
            else:
                await self.notifier().notify(
                    claimed.channel,
                    claimed.chat,
                    claimed.answer,
                )
                async with self.database().transaction() as session:
                    await DeliveryRepository(session).mark_notified(claimed.id)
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
        with guided(_Steers(self.database(), self.clock, claimed.id)):
            turn = asyncio.create_task(self._answer(claimed))
        try:
            while True:
                done, _ = await asyncio.wait({turn}, timeout=self.watch)
                if done:
                    return turn.result()
                async with self.database().transaction() as session:
                    if await DeliveryRepository(session).cancelled(claimed.id):
                        break
        finally:
            if not turn.done():
                turn.cancel()
                with suppress(asyncio.CancelledError):
                    await turn
        self.logger.info('Stopped the turn of cancelled run %s', claimed.id)
        return None

    async def _resolve_prompt(self, claimed: ClaimedDelivery) -> TurnPrompt:
        account = None
        handle = None
        display_name = None
        memory_scope = None
        bindings = tuple[tuple[str, str, str], ...]()
        cfg = self.config()
        identities = self.identities()
        if cfg is not None and identities is not None:
            trigger = cfg.section(TRIGGERS).root.get(claimed.trigger_name)
            if trigger is not None and trigger.as_handle:
                user = await identities.find_by_handle(trigger.as_handle)
                if user is not None:
                    account = str(user.id)
                    handle = user.handle
                    display_name = user.display_name
                    memory_scope = user.memory_scope
                    bindings = user.bindings
        return TurnPrompt(
            actor=f'trigger:{claimed.trigger_name}',
            text=claimed.prompt,
            account=account,
            handle=handle,
            display_name=display_name,
            memory_scope=memory_scope,
            bindings=bindings,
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
            policy=RoutingPolicy(agent=claimed.agent),
            prompts=(prompt,),
        )
        redis = self.redis()
        if claimed.session_mode == 'shared' and redis is not None:
            lock = RedisLock(
                redis,
                conversation_lock_key(channel, chat),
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
            await self.turns().handle(request, reply)
        return ''.join(reply.fragments).strip() or 'Trigger event processed.'
