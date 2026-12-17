import json
from pathlib import Path

import pytest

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
