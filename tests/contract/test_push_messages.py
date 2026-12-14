import json
from pathlib import Path

import pytest

from app.features.messages.schemas import PushMessageRequest


@pytest.mark.parametrize(
    'payload',
    json.loads(Path(__file__).with_name('push_messages.json').read_text()),
)
def test_push_message_contract(payload: dict[str, object]) -> None:
    request = PushMessageRequest.model_validate_json(json.dumps(payload))
    assert request.text == payload['text']


@pytest.mark.parametrize(
    'example',
    json.loads(Path(__file__).with_name('message_lifecycle.json').read_text()),
)
def test_lifecycle_contract(example: dict[str, object]) -> None:
    from app.features.messages.schemas import (
        CancelInteractionRequest,
        EditMessageRequest,
        MutationResult,
    )

    result = MutationResult.model_validate_json(json.dumps(example['response']))
    assert result.model_dump(mode='json') == example['response']
    if example['operation'] == 'cancel':
        CancelInteractionRequest.model_validate_json(json.dumps(example['body']))
    elif example['operation'] == 'edit':
        EditMessageRequest.model_validate_json(json.dumps(example['body']))
