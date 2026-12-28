import asyncio
from collections.abc import Callable
from datetime import timedelta

from app.contracts.messages import PushRetentionContract
from app.contracts.runs import RUN_CHANNEL
from app.contracts.tasks import TaskLifecycleContract
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.interactions.contracts import InteractionServiceContract
from lib.database import DatabaseContract
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock

from .config import RUNNERS
from .contracts import RunServiceContract, ScheduleServiceContract
from .services import POLL, Signals

SWEEP = 15.0


class RunSupervisor:
    service: Callable[[], RunServiceContract]
    schedules: Callable[[], ScheduleServiceContract]
    redis: Callable[[], RedisContract]
    database: Callable[[], DatabaseContract]
    signals: Signals
    config: Callable[[], HuginnConfig]
    has_schedules: Callable[[], bool]
    logger: Logger
    pushes: Callable[[], PushRetentionContract | None]
    tasks: list[asyncio.Task[None]]

    # NOTE: resolved lazily, so the app starts before the database answers
    def __init__(
        self,
        service: Callable[[], RunServiceContract],
        schedules: Callable[[], ScheduleServiceContract],
        redis: Callable[[], RedisContract],
        database: Callable[[], DatabaseContract],
        signals: Signals,
        config: Callable[[], HuginnConfig],
        logger: Logger,
        *,
        has_schedules: Callable[[], bool] = lambda: False,
        pushes: Callable[[], PushRetentionContract | None] = lambda: None,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
        chores: Callable[[], TaskLifecycleContract | None] = lambda: None,
    ) -> None:
        self.chores = chores
        self.interactions = interactions
        self.pushes = pushes
        self.service = service
        self.schedules = schedules
        self.redis = redis
        self.database = database
        self.signals = signals
        self.config = config
        self.has_schedules = has_schedules
        self.logger = logger
        self.tasks = []

    async def start(self) -> None:
        try:
            runners = self.config().section(RUNNERS).root
        except ConfigError:
            runners = {}
        try:
            scheduled = self.has_schedules()
        except ConfigError:
            scheduled = False
        # NOTE: every chat turn is a run, so waiters and the sweep are needed without runners
        tasks = [
            asyncio.create_task(self._listen()),
            asyncio.create_task(self._sweep()),
        ]
        if runners or scheduled:
            tasks.append(asyncio.create_task(self._dispatch()))
        self.tasks = tasks

    async def dispose(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    async def _listen(self) -> None:
        while True:
            try:
                async with self.database().listen(RUN_CHANNEL) as listener:
                    # NOTE: notifications sent while disconnected are gone; look once
                    self.signals.queued.fire()
                    self.signals.finished.fire()
                    self.signals.cancelled.fire()
                    while not listener.closed:
                        payloads = await listener.wait(POLL)
                        if 'queued' in payloads:
                            self.signals.queued.fire()
                        if 'finished' in payloads:
                            self.signals.finished.fire()
                        if 'cancelled' in payloads:
                            self.signals.cancelled.fire()
            except Exception:
                self.logger.exception('Run listener lost its connection; retrying')
            await asyncio.sleep(POLL)

    async def _sweep(self) -> None:
        while True:
            try:
                await self.service().sweep()
                if (interactions := self.interactions()) is not None:
                    await interactions.sweep()
                if (chores := self.chores()) is not None:
                    await chores.sweep()
                if (pushes := self.pushes()) is not None:
                    await pushes.sweep()
            except Exception:
                self.logger.exception('Run sweep failed')
            await asyncio.sleep(SWEEP)

    async def _dispatch(self) -> None:
        while True:
            try:
                lock = RedisLock(
                    self.redis(),
                    'huginn:schedules:dispatch',
                    ttl=timedelta(seconds=30),
                    logger=self.logger,
                )
                if await lock.acquire():
                    try:
                        await self.schedules().dispatch()
                    finally:
                        await lock.release()
            except Exception:
                self.logger.exception('Schedule dispatch failed')
            await asyncio.sleep(SWEEP)
