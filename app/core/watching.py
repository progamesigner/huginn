import asyncio
from collections.abc import Awaitable, Callable

from lib.observability import Logger

# NOTE: how long a stopped task may tidy up; whoever waits for its chat waits this long too
GRACE = 5.0
# NOTE: asyncio keeps no strong reference, so a task left behind could vanish midway
_left = set[asyncio.Task[object]]()


async def stop_when[T](
    task: asyncio.Task[T],
    stopped: Callable[[], Awaitable[bool]],
    interval: float,
    *,
    logger: Logger,
    woken: Callable[[], asyncio.Event] = asyncio.Event,
) -> bool:
    """Wait for `task`, cancelling it once `stopped` says so; True when it was stopped.

    It looks every `interval`, at once when `woken` fires, and when the task fails, since
    a stop refuses what the task writes. A task that ignores its cancellation is left.
    """

    async def look() -> bool:
        try:
            return await stopped()
        except Exception:
            # NOTE: a failed look is no reason to stop work that is going fine
            logger.exception('Could not check whether to stop; still waiting')
            return False

    try:
        event = woken()
        while not await _wait(task, event, interval):
            # NOTE: taken before the look, so a stop during it is not lost
            event = woken()
            if await look():
                return True
        failed = not task.cancelled() and task.exception() is not None
        return failed and await look()
    finally:
        if not task.done():
            await _cancel(task, logger)


async def _wait(task: asyncio.Task[object], event: asyncio.Event, limit: float) -> bool:
    waking = asyncio.create_task(event.wait())
    try:
        await asyncio.wait(
            {task, waking},
            timeout=limit,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        waking.cancel()
    return task.done()


async def _cancel(task: asyncio.Task[object], logger: Logger) -> None:
    def settle(done: asyncio.Task[object]) -> None:
        _left.discard(done)
        if not done.cancelled() and (error := done.exception()) is not None:
            logger.info('A stopped task ended with %s', type(error).__name__)

    _left.add(task)
    task.add_done_callback(settle)
    task.cancel()
    if not (await asyncio.wait({task}, timeout=GRACE))[0]:
        logger.warning('Left a stopped task that ignores its cancellation')
