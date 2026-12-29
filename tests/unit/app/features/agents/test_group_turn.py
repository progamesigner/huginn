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


async def test_group_shares_public_contributions_and_commits_once() -> None:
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
    assert len(handler.store.outputs) == 1
    assert [
        (part.agent, part.text) for part in handler.store.outputs[0].discussion_answers
    ] == [('scout', 'proposal'), ('editor', 'feedback')]
    assert handler.store.transcript.recorded == [(('What is the plan?',), 'conclusion')]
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


async def test_failed_discussion_never_publishes_a_partial_draft() -> None:
    handler, model = discussion(['proposal', ''])
    with pytest.raises(RuntimeError):
        await handler.handle(question(), RecordingReply())
    assert len(model.requests) == 2
    assert isinstance(handler.store, FakeStore)
    assert handler.store.outputs == []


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
        }
    )
    await handler.handle(request, RecordingReply())
    assert isinstance(handler.store, FakeStore)
    assert [part.agent for part in handler.store.outputs[0].discussion_answers] == list(
        expected[:-1]
    )
    assert len(model.requests) == len(expected)
    assert model.requests[-1].model == ('scout-model' if summary else 'observer')
    for i, call in enumerate(model.requests):
        for j in range(i):
            assert f'public-{j}' in str(call.messages)
        assert not call.tools
