import asyncio
from collections.abc import Callable
from datetime import timedelta

from app.contracts.channels import ChannelNotifierContract
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from lib.database import DatabaseContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .reply import TriggerReply
from .repositories.deliveries import ClaimedDelivery, DeliveryRepository

# NOTE: lease protects in-flight work across replicas while keeping DB transactions brief
DELIVERY_LEASE = timedelta(minutes=5)


class TriggerWorker:
    task: asyncio.Task[None] | None

    def __init__(
        self,
        enabled: Callable[[], bool],
        database: Callable[[], DatabaseContract],
        turns: Callable[[], TurnServiceContract],
        notifier: Callable[[], ChannelNotifierContract],
        clock: ClockContract,
        logger: Logger,
        *,
        lease: timedelta = DELIVERY_LEASE,
    ) -> None:
        self.enabled = enabled
        self.database = database
        self.turns = turns
        self.notifier = notifier
        self.clock = clock
        self.logger = logger
        self.lease = lease
        self.task = None

    async def start(self) -> None:
        if self.enabled():
            self.task = asyncio.create_task(self._run())

    async def dispose(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _run(self) -> None:
        while True:
            try:
                if await self.process():
                    continue
            except Exception:
                self.logger.exception(
                    'Trigger worker could not process the delivery queue',
                )
            await asyncio.sleep(2)

    async def process(self) -> bool:
        async with self.database().transaction() as session:
            claimed = await DeliveryRepository(session).claim_due(
                self.clock.now(),
                self.lease,
            )
        if claimed is None:
            return False

        # NOTE: run the LLM turn or outbound notify completely outside any DB transaction
        try:
            if claimed.answer is None:
                answer = await self._answer(claimed)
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
        return True

    async def _answer(self, claimed: ClaimedDelivery) -> str:
        reply = TriggerReply()
        if claimed.session_mode == 'shared':
            channel, chat = claimed.channel, claimed.chat
        else:
            channel, chat = f'trigger:{claimed.trigger_name}', str(claimed.delivery)
        request = TurnRequest(
            channel=channel,
            chat=chat,
            policy=RoutingPolicy(agent=claimed.agent),
            prompts=(
                TurnPrompt(
                    actor=f'trigger:{claimed.trigger_name}',
                    text=claimed.prompt,
                ),
            ),
        )
        await self.turns().handle(request, reply)
        return ''.join(reply.fragments).strip() or 'Trigger event processed.'
