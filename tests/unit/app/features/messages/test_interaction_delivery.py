from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import (
    ChannelError,
    MessageNotSentError,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.messages.interactions import CreateInteraction, InteractionHTTP
from app.features.messages.push_store import PushStore
from tests.helpers.message_http import bound_key
from tests.unit.app.features.interactions.test_tools import interaction


@pytest.mark.parametrize(
    'buttons',
    [
        [{'label': 'Yes', 'kind': 'decision', 'value': 'yes'}] * 11,
        [{'label': 'Yes', 'kind': 'decision', 'value': ''}],
        [{'label': 'Yes', 'kind': 'decision', 'value': 'x' * 2001}],
        [{'label': 'x' * 201, 'kind': 'decision', 'value': 'yes'}],
    ],
)
async def test_invalid_decisions_are_422_before_reservation(
    buttons: list[dict[str, str]],
) -> None:
    from tests.unit.app.features.messages.test_event_targets import event_client

    async with event_client(bound_key()) as (client, service):
        response = await client.post(
            '/v1/events',
            json={'kind': 'card', 'text': 'Choose', 'actions': buttons},
            headers={'Idempotency-Key': 'invalid'},
        )
    assert response.status_code == 422
    service._create.assert_not_awaited()


async def test_unknown_outcome_keeps_owned_reservation() -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.side_effect = RuntimeError('failed')
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    client = ApiClient(
        key='web',
        agents=frozenset(),
        messages=ApiMessageTarget(channel='primary', chat='42'),
    )
    endpoint = InteractionHTTP(interactions, AsyncMock(), store)
    with pytest.raises(RuntimeError):
        await endpoint.create(
            CreateInteraction(kind='ask_user', prompt='Why?'),
            client,
            'job',
        )
    store.forget.assert_not_awaited()


@pytest.mark.parametrize(('sent', 'status'), [(False, 'pending'), (True, 'cancelled')])
async def test_http_rejects_unsent_interaction_and_cancels_it(
    sent: bool,
    status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.app.features.interactions.test_services import service

    instance = service()
    asked = interaction().model_copy(update={'anchor_id': uuid4(), 'status': status})
    monkeypatch.setattr(instance, 'create', AsyncMock(return_value=(asked, sent)))
    cancel = AsyncMock()
    monkeypatch.setattr(instance, 'cancel_one', cancel, raising=False)
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    client = ApiClient(
        key='web',
        agents=frozenset(),
        messages=ApiMessageTarget(channel='primary', chat='42'),
    )
    endpoint = InteractionHTTP(instance, AsyncMock(), store)
    with pytest.raises(MessageNotSentError):
        await endpoint.create(
            CreateInteraction(kind='ask_user', prompt='Why?'),
            client,
            'job',
        )
    cancel.assert_awaited_once_with(asked.id)
    store.forget.assert_awaited_once_with('interactions:web', 'job')


async def test_unknown_http_target_raises_channel_error_and_releases_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList
    from tests.unit.app.features.interactions.test_services import service

    instance = service()
    asked = interaction().model_copy(update={'anchor_id': uuid4()})
    monkeypatch.setattr(instance, 'create', AsyncMock(return_value=(asked, False)))
    cancel = AsyncMock()
    monkeypatch.setattr(instance, 'cancel_one', cancel)
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    config = HuginnConfig(sections={'channels': ChannelConfigList({})})
    client = ApiClient(
        key='web',
        agents=frozenset(),
        messages=ApiMessageTarget(channel='primary', chat='42'),
    )
    endpoint = InteractionHTTP(instance, AsyncMock(), store, config)
    with pytest.raises(ChannelError):
        await endpoint.create(
            CreateInteraction(kind='ask_user', prompt='Why?'),
            client,
            'job',
        )
    cancel.assert_awaited_once_with(asked.id)
    store.forget.assert_awaited_once_with('interactions:web', 'job')


async def test_failed_legacy_interaction_reservation_is_409_and_never_forgotten() -> (
    None
):
    from unittest.mock import MagicMock

    from app.features.messages.exceptions import IdempotencyFailedError

    store = AsyncMock(spec=PushStore)
    store.reserve.side_effect = IdempotencyFailedError('Use a new Idempotency-Key')
    service = AsyncMock(spec=InteractionServiceContract)

    async def create(
        *args: object,
        acceptance: Callable[[AsyncSession], Awaitable[object]],
        **kwargs: object,
    ) -> None:
        await acceptance(MagicMock())

    service.create.side_effect = create
    client = ApiClient(
        key='web',
        agents=frozenset(),
        messages=ApiMessageTarget('primary', '42'),
    )
    for _ in range(2):
        with pytest.raises(IdempotencyFailedError) as caught:
            await InteractionHTTP(service, AsyncMock(), store).create(
                CreateInteraction(kind='ask_user', prompt='Why?'),
                client,
                'legacy',
            )
        assert caught.value.status == 409
    store.forget.assert_not_awaited()
    store.finish.assert_not_awaited()


async def test_durable_creation_returns_pending_without_waiting_for_transport() -> None:

    from app.contracts.channels import ChannelNotifierContract

    root = uuid4()
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.durable = True
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.durable = True
    card = interaction().model_copy(
        update={
            'anchor_id': root,
            'external_message_id': f'interaction:{root}',
            'delivery_status': 'pending',
        },
    )
    interactions.create.return_value = card, True
    store = AsyncMock(spec=PushStore)
    client = ApiClient(
        key='web',
        agents=frozenset(),
        messages=ApiMessageTarget(channel='primary', chat='42'),
    )
    receipt, replay = await InteractionHTTP(
        interactions,
        AsyncMock(),
        store,
    ).create(CreateInteraction(kind='ask_user', prompt='Accepted?'), client, 'key')
    assert not replay
    assert receipt.delivery_status == 'pending'
    assert receipt.external_message_id is None
    notifier.notify.assert_not_awaited()
    saved = store.finish.call_args.args[2]
    assert saved.delivery_status == 'pending'
    assert saved.delivery_event_id == root
