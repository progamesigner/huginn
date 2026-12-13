from unittest.mock import AsyncMock, MagicMock

import pytest

from app.features.agents.entities import SelectionPolicy
from app.features.interactions.answers import matching_response
from app.features.interactions.entities import Choice
from lib.decision import ChoiceAnswer, DecisionContract, DecisionResult
from tests.unit.app.features.interactions.test_tools import interaction


@pytest.mark.parametrize(
    ('text', 'index', 'via'),
    [
        ('1', 0, 'number'),
        ('  2 ', 1, 'number'),
        ('yEs', 0, 'text'),
        (' NO ', 1, 'text'),
    ],
)
async def test_exact_answers_need_no_decision_model(
    text: str,
    index: int,
    via: str,
) -> None:
    asked = interaction().model_copy(
        update={
            'choices': (
                Choice(label='Yes', value='yes'),
                Choice(label='No', value='no'),
            ),
        },
    )
    answer = await matching_response(asked, text, None, None, None)
    assert answer is not None
    assert answer[0].index == index
    assert answer[1] == via


async def test_reply_to_question_is_free_text() -> None:
    asked = interaction().model_copy(update={'external_message_id': '7'})
    answer = await matching_response(asked, 'Because I prefer it', '7', None, None)
    assert answer is not None
    assert answer[0].text == 'Because I prefer it'
    assert answer[1] == 'text'
    assert await matching_response(asked, 'maybe', None, None, None) is None


@pytest.mark.parametrize(
    ('choice', 'confidence', 'probabilities', 'expected'),
    [
        ('choice_0', 0.95, {'choice_0': 0.95, 'unrelated': 0.05}, 0),
        ('choice_0', 0.4, {'choice_0': 0.4, 'unrelated': 0.6}, None),
        ('choice_0', 0.9, {'choice_0': 0.5, 'unrelated': 0.45}, None),
        ('unrelated', 0.99, {'unrelated': 0.99}, None),
    ],
)
async def test_decision_answers_respect_router_thresholds(
    choice: str,
    confidence: float,
    probabilities: dict[str, float],
    expected: int | None,
) -> None:
    decisions = MagicMock(spec=DecisionContract)
    client = AsyncMock()
    decisions.client_for.return_value = client
    client.decide.return_value = DecisionResult(
        model='decision',
        answers={
            'answer': ChoiceAnswer(
                choice=choice,
                confidence=confidence,
                probabilities=probabilities,
            ),
        },
    )
    policy = SelectionPolicy(
        fallback='scout',
        engine='decision',
        model='decision',
        min_confidence=0.8,
        min_margin=0.2,
    )
    answer = await matching_response(
        interaction(),
        'sounds good to me',
        None,
        policy,
        decisions,
    )
    if expected is None:
        assert answer is None
    else:
        assert answer is not None
        assert answer[0].index == expected
    request = client.decide.call_args.args[0]
    assert set(request.questions) == {'answer'}
    assert 'free_text' in request.questions['answer'].criteria
    assert 'unrelated' in request.questions['answer'].criteria


async def test_decision_failure_leaves_message_unmatched() -> None:
    decisions = MagicMock(spec=DecisionContract)
    client = AsyncMock()
    decisions.client_for.return_value = client
    client.decide.side_effect = RuntimeError('unavailable')
    policy = SelectionPolicy(fallback='scout', engine='decision', model='decision')
    assert (
        await matching_response(interaction(), 'anything', None, policy, decisions)
        is None
    )


async def test_decision_can_pick_free_text() -> None:
    decisions = MagicMock(spec=DecisionContract)
    client = AsyncMock()
    decisions.client_for.return_value = client
    client.decide.return_value = DecisionResult(
        model='decision',
        answers={'answer': ChoiceAnswer(choice='free_text', confidence=0.99)},
    )
    policy = SelectionPolicy(
        fallback='scout',
        engine='decision',
        model='decision',
        min_confidence=0.8,
    )
    answer = await matching_response(
        interaction(),
        'my own explanation',
        None,
        policy,
        decisions,
    )
    assert answer is not None
    assert answer[0].text == 'my own explanation'


async def test_exact_choice_never_calls_decision_model() -> None:
    decisions = MagicMock(spec=DecisionContract)
    policy = SelectionPolicy(fallback='scout', engine='decision', model='decision')
    answer = await matching_response(interaction(), 'yes', None, policy, decisions)
    assert answer is not None
    decisions.client_for.assert_not_called()
