from unittest.mock import AsyncMock
from uuid import uuid4

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.features.interactions.contracts import InteractionServiceContract
from app.features.messages.interactions import CreateInteraction, InteractionHTTP
from app.features.messages.push_store import PushStore
from tests.unit.app.features.interactions.test_tools import interaction

_CLIENT = ApiClient(
    key='sleipnir_urd',
    agents=frozenset({'scout'}),
    messages=ApiMessageTarget(channel='primary', chat='42'),
)


async def test_api_card_carries_service_provenance_and_namespaced_key() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    card = interaction().model_copy(
        update={'agent': None, 'anchor_id': uuid4(), 'status': 'pending'},
    )
    service.create.return_value = (card, True)
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    endpoint = InteractionHTTP(service, AsyncMock(), store)
    await endpoint.create(
        CreateInteraction(
            kind='ask_user',
            prompt='今晚的日記',
            context={'job': 'journal'},
        ),
        _CLIENT,
        'key',
    )
    spec = service.create.call_args.args[2]
    assert spec.api_key == 'sleipnir_urd'
    assert spec.idempotency_key == 'interactions:key'
    assert spec.context == {'job': 'journal'}
