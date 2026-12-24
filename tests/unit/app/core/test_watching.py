import asyncio
from contextlib import suppress
from unittest.mock import patch

from app.core.watching import stop_when
from tests.helpers.logging import make_logger


async def test_stop_when_lets_a_task_finish_and_cancels_one_told_to_stop() -> None:
    async def quick() -> str:
        return 'done'

    finished = asyncio.create_task(quick())
    assert not await stop_when(finished, _never, 0.01, logger=make_logger())
    assert finished.result() == 'done'

    stuck = asyncio.create_task(asyncio.sleep(60))
    assert await stop_when(stuck, _always, 0.01, logger=make_logger())
    assert stuck.cancelled()


async def test_stop_when_keeps_waiting_through_a_failed_look() -> None:
    looks = list[int]()

    async def flaky() -> bool:
        looks.append(1)
        if len(looks) == 1:
            raise ConnectionError('database went away')
        return len(looks) > 2

    stuck = asyncio.create_task(asyncio.sleep(60))

    assert await stop_when(stuck, flaky, 0.01, logger=make_logger())
    assert len(looks) == 3


async def _never() -> bool:
    return False


async def _always() -> bool:
    return True


async def test_stop_when_leaves_a_task_that_ignores_its_cancellation() -> None:
    free = asyncio.Event()

    async def stubborn() -> None:
        while not free.is_set():
            with suppress(asyncio.CancelledError):
                await free.wait()
        raise RuntimeError('too late to matter')

    with patch('app.core.watching.GRACE', 0.05):
        task = asyncio.create_task(stubborn())
        async with asyncio.timeout(2):
            assert await stop_when(task, _always, 0.01, logger=make_logger())
    assert not task.done()
    free.set()
    await asyncio.wait({task}, timeout=2)
    assert task.done()


async def test_stop_when_looks_at_once_when_woken() -> None:
    woken, stop = asyncio.Event(), []

    async def stopped() -> bool:
        return bool(stop)

    task = asyncio.create_task(asyncio.sleep(60))
    waiting = asyncio.create_task(
        stop_when(task, stopped, 60, logger=make_logger(), woken=lambda: woken),
    )
    await asyncio.sleep(0.01)
    stop.append(True)
    woken.set()
    assert await asyncio.wait_for(waiting, 2)


async def test_stop_when_takes_a_failure_after_the_stop_for_the_stop() -> None:
    async def fails() -> None:
        raise RuntimeError('its write was refused')

    refused = asyncio.create_task(fails())
    assert await stop_when(refused, _always, 60, logger=make_logger())

    broken = asyncio.create_task(fails())
    assert not await stop_when(broken, _never, 60, logger=make_logger())
    assert isinstance(broken.exception(), RuntimeError)
