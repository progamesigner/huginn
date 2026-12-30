import asyncio
from collections.abc import Callable
from datetime import timedelta

from redis.exceptions import ConnectionError as RedisUnavailable
from redis.exceptions import TimeoutError as RedisTimeout

from app.contracts.channels import ChannelNotifierContract, MessageOptions
from app.contracts.runs import LocalRunsContract, QueuedTurn
from app.core.channels import conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import RunGuidance, TurnServiceContract, guided
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.identities.contracts import IdentityResolutionServiceContract
from lib.database import DatabaseContract
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock
from lib.temporal import ClockContract

from .config import TRIGGERS, DecisionTriggerConfig
from .reply import TriggerReply
from .repositories.deliveries import ClaimedDelivery, DeliveryRepository

_CONV_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_INTERVAL = 1.0


class TriggerTurns:
    def __init__(
        self,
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
    ) -> None:
        self.database = database
        self.turns = turns
        self.notifier = notifier
        self.runs = runs
        self.clock = clock
        self.logger = logger
        self.config = config
        self.redis = redis
        self.identities = identities

    async def answer(self, turn: QueuedTurn) -> None:
        async with self.database().session() as session:
            claimed = await DeliveryRepository(session).delivery(turn.claim)
        if claimed is None:
            return
        if claimed.answer is None:
            answer = turn.saved
            if answer is None:
                with guided(RunGuidance(self.runs(), claimed.claim)):
                    answer = await self._answer(claimed)
            async with self.database().transaction() as session:
                deliveries = DeliveryRepository(session)
                await deliveries.record_answer(
                    turn.claim,
                    answer.strip() or 'Trigger event processed.',
                    self.clock.now(),
                )
                claimed = await deliveries.delivery(turn.claim)
        if claimed is None or claimed.answer is None or claimed.event_id is None:
            return
        # The outbox owns delivery. Ask for the receipt of this event, never publish again.
        sent = await self.notifier().notify(
            claimed.channel,
            claimed.chat,
            claimed.answer,
            options=MessageOptions(urgency='normal'),
            event_id=claimed.event_id,
        )
        if sent is not None:
            async with self.database().transaction() as session:
                await DeliveryRepository(session).anchor(
                    turn.claim,
                    self.clock.now(),
                    sent.external_id,
                )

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
            if cfg is None or not claimed.named
            else cfg.section(TRIGGERS).root.get(claimed.trigger_name)
        )
        user = None
        if (
            identities is not None
            and trigger is not None
            and not isinstance(trigger, DecisionTriggerConfig)
            and trigger.as_handle
        ):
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
            claim=claimed.claim if claimed.session_mode == 'shared' else None,
            parent=claimed.claim if claimed.session_mode != 'shared' else None,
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
            while True:
                try:
                    if await lock.acquire():
                        break
                except RedisUnavailable, RedisTimeout:
                    self.logger.warning('Waiting for Redis to lock the topic')
                await asyncio.sleep(_LOCK_WAIT_INTERVAL)
            try:
                async with lock.renew():
                    await self.turns().handle(request, reply)
            finally:
                await lock.release()
        else:
            with (
                guided(None)
                if claimed.session_mode != 'shared'
                else guided(RunGuidance(self.runs(), claimed.claim))
            ):
                await self.turns().handle(request, reply)
        return ''.join(reply.fragments).strip() or 'Trigger event processed.'
