import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.features.messages.event_schemas import CreateEvent, Revision


@pytest.mark.parametrize(
    'payload',
    json.loads(Path(__file__).with_name('create_events.json').read_text()),
)
def test_create_event_contract(payload: dict[str, object]) -> None:
    request = CreateEvent.model_validate_json(json.dumps(payload))
    assert request.text == payload['text']


@pytest.mark.parametrize(
    'example',
    json.loads(Path(__file__).with_name('message_lifecycle.json').read_text()),
)
def test_lifecycle_contract(example: dict[str, object]) -> None:
    from app.features.messages.event_schemas import EventReceipt
    from app.features.messages.schemas import (
        CancelInteractionRequest,
    )

    result = EventReceipt.model_validate_json(json.dumps(example['response']))
    assert result.model_dump(mode='json') == example['response']
    if example['operation'] == 'cancellation':
        CancelInteractionRequest.model_validate_json(json.dumps(example['body']))
    elif example['operation'] == 'revision':
        Revision.model_validate_json(json.dumps(example['body']))


@pytest.mark.parametrize(
    'override',
    [
        {'target': {'channel': 'http', 'chat': 'private'}},
        {'respond': False},
        {'agent': None},
        {'model': 'demo/model'},
        {'effort': 'low'},
        {'workflow': 'custom'},
        {'tools': ['private']},
        {'discussion': ['extra']},
        {'participants': []},
        {'participants': ['guide']},
        {'participants': ['guide', 'guide']},
        {'participants': ['guide', ' ']},
        {'participants': ['other', 'guide']},
        {'participants': ['guide', *map(str, range(8))]},
        {'participants': None},
        {'rounds': True},
        {'rounds': '2'},
        {'rounds': 0},
        {'rounds': 5},
        {'reply_all': True},
        {'discuss': False, 'reply_all': 1},
        {'discuss': False, 'rounds': 1},
        {'discuss': False, 'participants': ['guide', 'other']},
        {'discuss': False, 'reply_all': True, 'rounds': 1},
        {'discuss': False, 'reply_all': True, 'max_completion_tokens': 10},
        {'discuss': False, 'reply_all': True, 'target': None},
        {'discuss': False, 'reply_all': True, 'respond': False},
    ],
)
def test_discussion_rejects_private_targets_and_client_overrides(
    override: dict[str, object],
) -> None:
    valid = {
        'text': 'Discuss the options',
        'target': {
            'channel': 'http-group',
            'chat': '10000000-0000-4000-8000-000000000001',
        },
        'agent': 'guide',
        'respond': True,
        'discuss': True,
    }
    assert CreateEvent.model_validate(valid).discuss
    with pytest.raises(ValidationError):
        CreateEvent.model_validate({**valid, **override})


def test_group_defaults_preserve_existing_idempotency_keys() -> None:
    request = CreateEvent(text='Hello')
    assert {'reply_all', 'participants', 'rounds'}.isdisjoint(
        request.model_dump(mode='json'),
    )
