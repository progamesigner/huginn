import asyncio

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
