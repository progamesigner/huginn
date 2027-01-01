from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.features.agents.config import DefaultsConfig
from app.features.agents.discussion import DiscussionChair, run_discussion
from tests.helpers.replies import RecordingReply

from .test_group_turn import discussion, question


@pytest.mark.parametrize(
    ('responses', 'order', 'messages'),
    [
        (
            ['[[next:3]]\nplan', '[[agree]]', '[[agree]]', 'summary'],
            'ACBA',
            ['plan', 'summary'],
        ),
        (
            ['plan', '[[pass]]', '[[agree]]', '[[pass]]', '[[agree]]', 'summary'],
            'ABCABA',
            ['plan', 'summary'],
        ),
        (
            ['one', '[[agree]]', 'two', '[[agree]]', '[[agree]]', 'summary'],
            'ABCABA',
            ['one', 'two', 'summary'],
        ),
        (['[[pass]]'] * 6 + ['summary'], 'ABCABCA', ['summary']),
        (['[[agree]]'] * 6 + ['summary'], 'ABCABCA', ['summary']),
        (
            ['[[next:99]]\nx', '[[next:1]]\ny', '[[next:3]]\nz', 'a', 'b', 'c', 'end'],
            'ABCABCA',
            [*'xyzabc', 'end'],
        ),
    ],
)
async def test_only_unanimity_on_the_latest_proposal_shortens_discussion(
    responses: list[str],
    order: str,
    messages: list[str],
) -> None:
    speak = AsyncMock(side_effect=responses)
    publish = AsyncMock()
    result = await run_discussion(
        speakers=tuple('ABC'),
        max_rounds=7,
        max_calls=7,
        timeout_seconds=5,
        speak=speak,
        publish=publish,
        should_stop=AsyncMock(return_value=False),
        chair=DiscussionChair(),
    )
    assert result.reason == 'completed'
    assert ''.join(call.args[0] for call in speak.await_args_list) == order
    assert result.calls == len(order)
    assert [turn.text for turn in result.turns] == messages
    assert [turn.final for turn in result.turns] == [False] * (len(messages) - 1) + [
        True,
    ]
    assert publish.await_count == len(messages)


async def test_autonomy_is_opt_in_and_summary_sees_only_public_text() -> None:
    handler, model = discussion(['plan', '[[agree]]', 'summary'])
    handler.defaults = DefaultsConfig.model_validate(
        {'discussion': {'autonomous': True}},
    )
    await handler.handle(
        question().model_copy(update={'discussion_rounds': 4}),
        RecordingReply(),
    )
    assert len(model.requests) == 3
    assert '[[agree]]' in str(model.requests[1].messages)
    assert '[[agree]]' not in str(model.requests[2].messages)
    assert 'plan' in str(model.requests[2].messages)
    assert 'final answer' in str(model.requests[2].messages)


async def test_reply_all_keeps_one_answer_each() -> None:
    handler, model = discussion(['first', 'second'])
    handler.defaults = DefaultsConfig.model_validate(
        {'discussion': {'autonomous': True}},
    )
    await handler.handle(
        question().model_copy(update={'discussion_summary': False}),
        RecordingReply(),
    )
    assert len(model.requests) == 2
    assert '[[agree]]' not in str(model.requests[0].messages)


@pytest.mark.parametrize('first_correction', [2, 3])
async def test_steering_invalidates_votes_even_if_a_speaker_passes(
    first_correction: int,
) -> None:
    from app.contracts.runs import RunSteer
    from app.features.agents.contracts import guided

    class Corrections:
        def __init__(self) -> None:
            self.next = iter(
                [
                    *[()] * (first_correction - 1),
                    (RunSteer(text='new constraint'),),
                    (RunSteer(text='another constraint'),),
                ],
            )

        async def take(self, to: UUID | None = None) -> tuple[RunSteer, ...]:
            return next(self.next, ())

    handler, model = discussion(['plan', '[[agree]]', '[[pass]]', 'revised', 'summary'])
    handler.defaults = DefaultsConfig.model_validate(
        {'discussion': {'autonomous': True}},
    )
    with guided(Corrections()):
        await handler.handle(
            question().model_copy(update={'discussion_rounds': 2}),
            RecordingReply(),
        )
    assert len(model.requests) == 5
    assert 'new constraint' in str(model.requests[first_correction - 1].messages)
    assert 'Round 2.' in str(model.requests[2].messages)
    messages = str(model.requests[-1].messages)
    assert 'final answer' in messages
    assert messages.count('new constraint') == messages.count('another constraint') == 1


async def test_telegram_shared_single_does_not_inherit_personal_tools() -> None:
    handler, model = discussion(['answer'])
    request = question().model_copy(update={'discussion': (), 'public_group': True})
    await handler.handle(request, RecordingReply())
    assert not model.requests[0].tools
