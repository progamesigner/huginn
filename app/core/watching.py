import asyncio
from collections.abc import Awaitable, Callable

from lib.observability import Logger


async def stop_when[T](
    task: asyncio.Task[T],
    stopped: Callable[[], Awaitable[bool]],
    interval: float,
    *,
    logger: Logger,
) -> bool:
    """Wait for `task`, cancelling it once `stopped` says so; True when it was stopped."""
    try:
        while not (await asyncio.wait({task}, timeout=interval))[0]:
            try:
                if await stopped():
                    return True
            except Exception:
                # NOTE: a failed look is no reason to stop work that is going fine
                logger.exception('Could not check whether to stop; still waiting')
        return False
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
