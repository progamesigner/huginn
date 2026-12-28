import pytest
from pydantic import ValidationError

from app.features.messages.event_schemas import CreateEvent
from app.features.messages.exceptions import InvalidModelOptionsError
from app.features.messages.model_options import validate_options
from tests.helpers.http_api import api_key, blob_client, make_config, model_config
from tests.unit.app.features.agents.test_turn_handler import request
from tests.unit.app.features.messages.test_http_send import bearer


async def test_only_the_keys_choices_and_common_efforts_are_offered() -> None:
    async with blob_client(model_config()) as client:
        response = await client.get('/v1/models?agent=scout', headers=bearer())
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'no-store'
        data = response.json()
        assert [item['id'] for item in data['data']] == [
            'gateway/vendor/model',
            'google/gemini-2.5-pro',
        ]
        assert 'none' in data['data'][0]['efforts']
        assert data['data'][1]['efforts'] == ['low', 'medium', 'high']
        assert data['defaults'] == {
            'model': 'gateway/default',
            'effort': 'medium',
            'efforts': ['low', 'medium', 'high'],
        }
        forbidden = await client.get('/v1/models?agent=other', headers=bearer())
        assert forbidden.status_code == 403
        assert (await client.get('/v1/models?agent=scout')).status_code == 401


async def test_models_require_reply_permission() -> None:
    async with blob_client(make_config(api_key())) as client:
        response = await client.get('/v1/models?agent=scout', headers=bearer())
        assert response.status_code == 403


@pytest.mark.parametrize('runner', [True, False])
def test_effort_must_work_for_the_whole_chain_unless_pinned(runner: bool) -> None:
    config = model_config(runner=runner)
    turn = request('hi').model_copy(update={'effort': 'high' if runner else 'max'})
    with pytest.raises(InvalidModelOptionsError):
        validate_options(config, 'scout', turn)
    pinned = turn.model_copy(update={'model': 'gateway/vendor/model'})
    validate_options(config, 'scout', pinned)


def test_omitting_options_keeps_existing_fingerprints() -> None:
    body = CreateEvent(text='hi', respond=True).model_dump(mode='json')
    assert 'model' not in body
    assert 'effort' not in body


@pytest.mark.parametrize(
    'options',
    [
        {'model': 'bare', 'respond': True},
        {'model': 'p/m'},
        {'effort': 'high'},
        {'effort': 'unknown', 'respond': True},
    ],
)
def test_invalid_reply_options_are_rejected(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CreateEvent.model_validate({'text': 'hi', **options})
