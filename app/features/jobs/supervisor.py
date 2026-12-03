import asyncio
from collections.abc import Callable

from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from lib.database import DatabaseContract
from lib.observability import Logger

from .config import RUNNERS
from .contracts import JobServiceContract
from .repositories.repository import CHANNEL
from .services import POLL, Signals

SWEEP = 15.0


class JobSupervisor:
    """Wakes waiters on NOTIFY and sweeps overdue work in the background."""

    service: Callable[[], JobServiceContract]
    database: Callable[[], DatabaseContract]
    signals: Signals
    config: Callable[[], HuginnConfig]
    logger: Logger
    tasks: list[asyncio.Task[None]]

    # NOTE: resolved lazily, so an app with no runners starts without a database
    def __init__(
        self,
        service: Callable[[], JobServiceContract],
        database: Callable[[], DatabaseContract],
        signals: Signals,
        config: Callable[[], HuginnConfig],
        logger: Logger,
    ) -> None:
        self.service = service
        self.database = database
        self.signals = signals
        self.config = config
        self.logger = logger
        self.tasks = []

    async def start(self) -> None:
        # NOTE: with no runner configured nothing can claim, so nothing needs watching
        try:
            runners = self.config().section(RUNNERS).root
        except ConfigError:
            return
        if not runners:
            return
        self.tasks = [
            asyncio.create_task(self._listen()),
            asyncio.create_task(self._sweep()),
        ]

    async def dispose(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    async def _listen(self) -> None:
        while True:
            try:
                async with self.database().listen(CHANNEL) as listener:
                    # NOTE: notifications sent while disconnected are gone; look once
                    self.signals.queued.fire()
                    self.signals.finished.fire()
                    while not listener.closed:
                        payloads = await listener.wait(POLL)
                        if 'queued' in payloads:
                            self.signals.queued.fire()
                        if 'finished' in payloads:
                            self.signals.finished.fire()
            except Exception:
                self.logger.exception('Job listener lost its connection; retrying')
            await asyncio.sleep(POLL)

    async def _sweep(self) -> None:
        while True:
            try:
                await self.service().sweep()
            except Exception:
                self.logger.exception('Job sweep failed')
            await asyncio.sleep(SWEEP)
