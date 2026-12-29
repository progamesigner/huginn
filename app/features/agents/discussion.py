import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal

type DiscussionReason = Literal[
    'completed',
    'stopped',
    'call_limit',
    'timeout',
    'speaker_failed',
    'publish_failed',
    'control_failed',
]


@dataclass(frozen=True, slots=True)
class DiscussionTurn:
    round_number: int
    speaker: str
    text: str


@dataclass(frozen=True, slots=True)
class DiscussionResult:
    reason: DiscussionReason
    turns: tuple[DiscussionTurn, ...]
    calls: int


async def run_discussion(
    *,
    speakers: Sequence[str],
    max_rounds: int,
    max_calls: int,
    timeout_seconds: float,
    speak: Callable[[str, tuple[DiscussionTurn, ...]], Awaitable[str]],
    publish: Callable[[DiscussionTurn], Awaitable[None]],
    should_stop: Callable[[], Awaitable[bool]],
) -> DiscussionResult:
    """Run one authorized group in order, counting each attempted speaker call."""
    order = tuple(speakers)
    if (
        isinstance(speakers, str)
        or len(set(order)) != len(order)
        or len(order) < 2
        or any(not name.strip() for name in order)
    ):
        raise ValueError('expected at least two distinct speakers')
    if (
        type(max_rounds) is not int
        or max_rounds < 1
        or type(max_calls) is not int
        or max_calls < 1
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError('discussion budget requires positive finite limits')

    turns = tuple[DiscussionTurn, ...]()
    calls = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds

    def check_deadline() -> None:
        # A callback can return without yielding to the event loop's timeout handler.
        if loop.time() >= deadline:
            raise TimeoutError

    failure = 'control_failed'
    # Callback errors may contain private text. Report only the failed stage.
    with suppress(Exception):
        try:
            async with asyncio.timeout_at(deadline):
                for index in range(max_rounds):
                    if calls >= max_calls:
                        return DiscussionResult('call_limit', turns, calls)
                    failure = 'control_failed'
                    stopped = await should_stop()
                    check_deadline()
                    if stopped:
                        return DiscussionResult('stopped', turns, calls)

                    speaker = order[index % len(order)]
                    failure = 'speaker_failed'
                    calls += 1
                    text = await speak(speaker, turns)
                    check_deadline()
                    if not text.strip():
                        return DiscussionResult('speaker_failed', turns, calls)

                    failure = 'control_failed'
                    stopped = await should_stop()
                    check_deadline()
                    if stopped:
                        return DiscussionResult('stopped', turns, calls)
                    turn = DiscussionTurn(index + 1, speaker, text)
                    failure = 'publish_failed'
                    await publish(turn)
                    turns += (turn,)
                    check_deadline()
        except TimeoutError:
            return DiscussionResult('timeout', turns, calls)
        return DiscussionResult('completed', turns, calls)
    return DiscussionResult(failure, turns, calls)
