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
