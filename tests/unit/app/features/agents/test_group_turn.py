from uuid import UUID

import pytest

from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.agents.services import TurnHandler
from lib.llm import FinishChunk, TextChunk
from tests.helpers.replies import RecordingReply

from .test_turn_handler import FakeLLM, FakeSource, FakeStore, agents, handler_with


def question() -> TurnRequest:
    return TurnRequest(
        channel='room',
        chat='42',
        group=True,
        policy=RoutingPolicy(agent='scout', allowed=frozenset({'scout', 'editor'})),
        prompts=(TurnPrompt(actor='person', text='What is the plan?'),),
        discussion=('scout', 'editor'),
    )


def discussion(texts: list[str]) -> tuple[TurnHandler, FakeLLM]:
    model = FakeLLM(
        [[TextChunk(text=text), FinishChunk(reason='stop')] for text in texts],
    )
    handler = handler_with(model, FakeSource('private_tool'))
    handler.router.agents = {
        **agents(),
        'editor': agents()['scout'].model_copy(
            update={
                'use': ('openai/review-model',),
                'instructions': 'review carefully',
            },
        ),
    }
    return handler, model


async def test_group_shares_public_contributions_and_publishes_each_answer() -> None:
    handler, model = discussion(['proposal', 'feedback', 'conclusion'])
    reply = RecordingReply()
    await handler.handle(question(), reply)
    assert [r.model for r in model.requests] == [
        'scout-model',
        'review-model',
        'scout-model',
    ]
    assert all(not r.tools for r in model.requests)
    assert 'proposal' in str(model.requests[1].messages)
    assert 'feedback' in str(model.requests[2].messages)
    assert 'review carefully' not in str(model.requests[2].messages)
    assert isinstance(handler.store, FakeStore)
    assert [item.answering['model'] for item in handler.store.outputs] == [
        'scout-model',
        'review-model',
        'scout-model',
    ]
    assert [text for _, text in handler.store.transcript.recorded] == [
        'proposal',
        'feedback',
        'conclusion',
    ]
    assert reply.finished


@pytest.mark.parametrize('private', [True, False])
async def test_invalid_group_does_not_call_a_model(private: bool) -> None:
    handler, model = discussion(['proposal'])
    request = question().model_copy(
        update={
            'group': not private,
            'discussion': ('scout', 'editor' if private else 'outsider'),
        },
    )
    with pytest.raises(ValueError, match='Invalid discussion'):
        await handler.handle(request, RecordingReply())
    assert not model.requests


async def test_failed_discussion_keeps_only_finished_answers() -> None:
    handler, model = discussion(['proposal', ''])
    with pytest.raises(RuntimeError):
        await handler.handle(question(), RecordingReply())
    assert len(model.requests) == 2
    assert isinstance(handler.store, FakeStore)
    assert handler.store.transcript.recorded == [(('What is the plan?',), 'proposal')]


async def test_http_group_single_answer_excludes_dynamic_tools_and_hooks() -> None:
    handler, model = discussion(['answer'])
    request = question().model_copy(
        update={'channel': 'http:group:42', 'discussion': ()},
    )
    await handler.handle(request, RecordingReply())
    assert not model.requests[0].tools


@pytest.mark.parametrize(('rounds', 'summary'), [(1, False), (2, True), (3, False)])
async def test_each_speaker_gets_every_round(rounds: int, summary: bool) -> None:
    order = ('scout', 'editor', 'observer')
    expected = order * rounds + (('scout',) if summary else ())
    handler, model = discussion([f'public-{i}' for i in range(len(expected))])
    handler.router.agents = {
        **handler.router.agents,
        'observer': agents()['scout'].model_copy(update={'use': ('openai/observer',)}),
    }
    request = question().model_copy(
        update={
            'discussion': order,
            'discussion_rounds': rounds,
            'discussion_summary': summary,
            'policy': RoutingPolicy(agent='scout', allowed=frozenset(order)),
        },
    )
    await handler.handle(request, RecordingReply())
    assert isinstance(handler.store, FakeStore)
    assert [item.answering['model'] for item in handler.store.outputs] == [
        request.model for request in model.requests
    ]
    assert len(model.requests) == len(expected)
    assert model.requests[-1].model == ('scout-model' if summary else 'observer')
    for i, call in enumerate(model.requests):
        for j in range(i):
            assert f'public-{j}' in str(call.messages)
        assert not call.tools


async def test_a_correction_reaches_every_later_speaker_in_order() -> None:
    from app.contracts.runs import RunSteer
    from app.features.agents.contracts import guided

    class Corrections:
        def __init__(self) -> None:
            self.next = iter([(), (RunSteer(text='move to Friday'),)])

        async def take(self, to: UUID | None = None) -> tuple[RunSteer, ...]:
            return next(self.next, ())

    handler, model = discussion(['Monday', 'Friday', 'confirmed', 'review', 'summary'])
    with guided(Corrections()):
        await handler.handle(
            question().model_copy(update={'discussion_rounds': 2}),
            RecordingReply(),
        )
    assert 'move to Friday' not in str(model.requests[0].messages)
    for request in model.requests[1:]:
        content = str(request.messages)
        assert content.count('move to Friday') == 1
        assert content.index('Monday') < content.index('move to Friday')


async def test_eight_speakers_share_one_history_snapshot_per_agent() -> None:
    names = tuple(f'bot-{index}' for index in range(8))
    handler, model = discussion([f'text-{index}' for index in range(33)])
    handler.router.agents = dict.fromkeys(names, agents()['scout'])
    request = question().model_copy(
        update={
            'policy': RoutingPolicy(agent=names[0], allowed=frozenset(names)),
            'discussion': names,
            'discussion_rounds': 4,
        },
    )
    await handler.handle(request, RecordingReply())
    assert len(model.requests) == 33
    assert isinstance(handler.store, FakeStore)
    assert len(handler.store.prepared) == len(names)
    assert len(handler.store.outputs) == 33


@pytest.mark.parametrize('rounds', [0, 5])
async def test_invalid_round_count_rejected_before_spending_calls(rounds: int) -> None:
    handler, model = discussion([])
    with pytest.raises(ValueError, match='Invalid discussion'):
        await handler.handle(
            question().model_copy(update={'discussion_rounds': rounds}),
            RecordingReply(),
        )
    assert not model.requests


@pytest.mark.parametrize(
    'overrides',
    [
        {'min_agents': 1},
        {'min_agents': 4, 'max_agents': 3},
        {'min_rounds': 0},
        {'min_rounds': 3, 'max_rounds': 2},
        {'max_rounds': True},
        {'max_agents': '10'},
    ],
)
def test_invalid_group_limits(overrides: dict[str, object]) -> None:
    from pydantic import ValidationError

    from app.features.agents.config import DefaultsConfig

    with pytest.raises(ValidationError):
        DefaultsConfig.model_validate({'discussion': overrides})


async def test_configured_limits_allow_nine_agents_and_five_rounds() -> None:
    from app.features.agents.config import DefaultsConfig

    handler, model = discussion(['answer'] * 46)
    handler.defaults = DefaultsConfig.model_validate(
        {'discussion': {'max_agents': 9, 'max_rounds': 5}},
    )
    names = tuple(f'bot-{index}' for index in range(9))
    handler.router.agents = dict.fromkeys(names, agents()['scout'])
    request = question().model_copy(
        update={
            'policy': RoutingPolicy(agent=names[0], allowed=frozenset(names)),
            'discussion': names,
            'discussion_rounds': 5,
        },
    )
    restored = TurnRequest.model_validate_json(request.model_dump_json())
    await handler.handle(restored, RecordingReply())
    assert len(model.requests) == 46
