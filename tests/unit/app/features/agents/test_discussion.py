import asyncio
from unittest.mock import AsyncMock, call

import pytest

from app.features.agents.discussion import (
    DiscussionResult,
    DiscussionTurn,
    run_discussion,
)


async def test_round_robin_uses_confirmed_checkpoints_only() -> None:
    speakers = ['A', 'B']
    published = list[DiscussionTurn]()

    async def speak(speaker: str, history: tuple[DiscussionTurn, ...]) -> str:
        assert history == tuple(published)
        speakers.reverse()
        return f'{speaker}{len(history) + 1}'

    async def publish(turn: DiscussionTurn) -> None:
        published.append(turn)

    result = await run_discussion(
        speakers=speakers,
        max_rounds=3,
        max_calls=3,
        timeout_seconds=5,
        speak=speak,
        publish=publish,
        should_stop=AsyncMock(return_value=False),
    )
    expected = (
        DiscussionTurn(1, 'A', 'A1'),
        DiscussionTurn(2, 'B', 'B2'),
        DiscussionTurn(3, 'A', 'A3', final=True),
    )
    assert tuple(published) == expected
    assert result == DiscussionResult('completed', expected, 3)


@pytest.mark.parametrize(
    ('reason', 'calls'),
    [
        ('call_limit', 1),
        ('stopped', 1),
        ('control_failed', 1),
        ('speaker_failed', 2),
        ('publish_failed', 2),
    ],
)
async def test_stops_at_first_failure_or_limit(
    reason: str,
    calls: int,
) -> None:
    error = RuntimeError('private')
    stop = AsyncMock(
        side_effect=[
            False,
            False,
            error if reason == 'control_failed' else reason == 'stopped',
            False,
        ],
    )
    speak = AsyncMock(
        side_effect=['one', error if reason == 'speaker_failed' else 'two'],
    )
    publish = AsyncMock(side_effect=[None, error])
    first = DiscussionTurn(1, 'A', 'one')
    result = await run_discussion(
        speakers=['A', 'B'],
        max_rounds=3,
        max_calls=1 if reason == 'call_limit' else 3,
        timeout_seconds=5,
        speak=speak,
        publish=publish,
        should_stop=stop,
    )
    assert result.reason == reason
    assert result.calls == speak.await_count == calls
    assert result.turns == (first,)
    assert publish.await_count == 1 + (reason == 'publish_failed')
    assert publish.await_args_list[0] == call(first)


@pytest.mark.parametrize(
    ('reply', 'reason'),
    [('draft', 'stopped'), ('  ', 'speaker_failed')],
)
async def test_discards_stopped_or_blank_draft(reply: str, reason: str) -> None:
    publish = AsyncMock()
    result = await run_discussion(
        speakers=['A', 'B'],
        max_rounds=3,
        max_calls=3,
        timeout_seconds=5,
        speak=AsyncMock(return_value=reply),
        publish=publish,
        should_stop=AsyncMock(side_effect=[False, True]),
    )
    assert result.reason == reason
    assert result.calls == 1
    assert not result.turns
    publish.assert_not_awaited()


@pytest.mark.parametrize('stage', ['control', 'speaker', 'publish'])
async def test_deadline_includes_all_callbacks(stage: str) -> None:
    async def hang(*_args: object) -> None:
        await asyncio.Event().wait()

    result = await run_discussion(
        speakers=['A', 'B'],
        max_rounds=3,
        max_calls=3,
        timeout_seconds=0.02,
        speak=AsyncMock(
            side_effect=hang if stage == 'speaker' else None,
            return_value='one',
        ),
        publish=AsyncMock(side_effect=hang),
        should_stop=AsyncMock(
            side_effect=hang if stage == 'control' else None,
            return_value=False,
        ),
    )
    assert result == DiscussionResult('timeout', (), int(stage != 'control'))


async def test_caller_cancellation_propagates() -> None:
    with pytest.raises(asyncio.CancelledError):
        await run_discussion(
            speakers=['A', 'B'],
            max_rounds=3,
            max_calls=3,
            timeout_seconds=5,
            speak=AsyncMock(side_effect=asyncio.CancelledError),
            publish=AsyncMock(),
            should_stop=AsyncMock(return_value=False),
        )


@pytest.mark.parametrize(
    ('speakers', 'rounds', 'calls', 'seconds'),
    [
        ([], 1, 1, 1),
        (['A', 'A'], 1, 1, 1),
        (['A', 'B'], 0, 1, 1),
        (['A', 'B'], 1, -1, 1),
        (['A', 'B'], 1, 1, 0),
        (['A', 'B'], 1, 1, float('nan')),
        (['A', 'B'], 1, 1, float('inf')),
    ],
)
async def test_invalid_plan_never_starts(
    speakers: list[str],
    rounds: int,
    calls: int,
    seconds: float,
) -> None:
    stop = AsyncMock()
    with pytest.raises(ValueError, match=r'speakers|budget'):
        await run_discussion(
            speakers=speakers,
            max_rounds=rounds,
            max_calls=calls,
            timeout_seconds=seconds,
            speak=AsyncMock(),
            publish=AsyncMock(),
            should_stop=stop,
        )
    stop.assert_not_awaited()
