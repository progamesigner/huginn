from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest

from app.contracts.channels import (
    ChannelGatewayContract,
    ChannelGatewayFactoryContract,
    InboundMessage,
)
from app.core.config.registry import HuginnConfig
from app.features.channels.config import ChannelConfigList
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.service import TelegramMessageHandler
from app.features.channels.telegram.turns import TelegramTurnProcessor
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import InteractionResponse
from app.features.interactions.exceptions import InteractionRefusedError
from lib.concurrency import TaskSupervisor
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.channels.telegram.test_telegram_webhook import make_redis
from tests.unit.app.features.channels.telegram.test_turn_processor import (
    FakeGateway,
    FakeIdentities,
    FakeTranscription,
    FakeTurns,
    channel,
    inbound,
)
from tests.unit.app.features.interactions.test_tools import interaction


@pytest.mark.parametrize(
    ('agent', 'chat_turn'),
    [('scout', False), (None, True), (None, False)],
)
@pytest.mark.parametrize(
    'refusal',
    [
        None,
        'already answered',
        'not yours',
        'link your account first',
        'expired',
        'cancelled',
    ],
)
async def test_presses_acknowledge_and_only_success_enters_pipeline(
    refusal: str | None,
    agent: str | None,
    chat_turn: bool,
) -> None:
    configured = channel()
    gateway = AsyncMock(spec=ChannelGatewayContract)
    gateways = MagicMock(spec=ChannelGatewayFactoryContract)
    gateways.gateway.return_value = gateway
    actor = AsyncMock(spec=TelegramChatActor)
    identities = AsyncMock(spec=IdentityResolutionServiceContract)
    account = uuid4()
    identities.resolve.return_value = LinkedPrincipal(
        user_id=account,
        external_identity_id=uuid4(),
        handle='person',
    )
    service = AsyncMock(spec=InteractionServiceContract)
    answered = interaction().model_copy(
        update={
            'agent': agent,
            'chat_turn': chat_turn,
            'response': InteractionResponse(index=0, value='yes', via='button'),
            'status': 'resolved',
        },
    )
    service.resolve.return_value = answered
    if refusal is not None:
        service.resolve.side_effect = InteractionRefusedError(
            refusal,
            reason={
                'not yours': 'not_yours',
                'link your account first': 'link_required',
                'expired': 'expired',
            }.get(refusal, 'refused'),
        )
    supervisor = TaskSupervisor(logger=make_logger())
    handler = TelegramMessageHandler(
        HuginnConfig(sections={'channels': ChannelConfigList({'primary': configured})}),
        make_redis(set()),
        gateways,
        FakeClock(),
        actor,
        supervisor,
        logger=make_logger(),
        identities=lambda: identities,
        interactions=lambda: service,
    )
    message = InboundMessage(
        channel='primary',
        chat='42',
        event='1',
        id='7',
        kind='telegram',
        text=f'i:{answered.id.hex}:0',
        user='person',
        callback_query_id='query',
        interaction_id=answered.id,
        interaction_choice_index=0,
    )
    await handler.handle(message)
    await supervisor.drain()
    gateway.acknowledge.assert_not_awaited()
    gateway.answer_callback.assert_awaited_once()
    identities.resolve.assert_awaited_once()
    if refusal is None:
        actor.handle.assert_not_awaited()
        assert service.resolve.call_args.kwargs['inbound'][0] == message
        assert gateway.answer_callback.call_args.kwargs['show_alert'] is False
    else:
        actor.handle.assert_not_awaited()
        assert gateway.answer_callback.call_args.kwargs['show_alert'] is True
        from app.features.notices.rendering import render_text

        code = {
            'not yours': 'not_yours',
            'link your account first': 'link_required',
            'expired': 'expired',
        }.get(refusal, 'refused')
        assert gateway.answer_callback.call_args.kwargs['text'] == render_text(
            'callback.' + code,
            {},
            'en',
        )
    await handler.handle(message)
    await supervisor.drain()
    service.resolve.assert_awaited_once()


@pytest.mark.parametrize('press', [True, False])
async def test_answer_routes_to_asking_agent_and_keeps_resolved_until_execution(
    press: bool,
) -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    answered = interaction().model_copy(
        update={
            'agent': 'concierge',
            'response': InteractionResponse(index=0, value='yes', via='button'),
            'status': 'resolved',
        },
    )
    service.get.return_value = answered
    service.match.return_value = answered
    turns = FakeTurns()
    gateway = FakeGateway()
    processor = TelegramTurnProcessor(
        turns,
        FakeIdentities(frozenset({'77'})),
        lambda _: gateway,
        FakeTranscription(),
        MagicMock(),
        logger=make_logger(),
        interactions=lambda: service,
    )
    message = inbound(1, text='Yes')
    if press:
        message = message.model_copy(
            update={'interaction_id': answered.id, 'interaction_choice_index': 0},
        )
    request = await processor._request(channel(), gateway, (message,))
    assert request.policy.agent == 'concierge'
    assert request.prompts[0].text == '[Answer to "Continue?": Yes]'
    assert request.prompts[0].interaction_id == answered.id
    assert answered.status == 'resolved'


async def test_queued_answers_for_different_agents_are_separate_turns() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    first = interaction().model_copy(
        update={
            'agent': 'scout',
            'response': InteractionResponse(index=0, value='yes', via='button'),
            'status': 'resolved',
        },
    )
    second = first.model_copy(update={'id': uuid4(), 'agent': 'concierge'})
    service.get.side_effect = [first, second]
    turns = FakeTurns()
    gateway = FakeGateway()
    processor = TelegramTurnProcessor(
        turns,
        FakeIdentities(frozenset({'77'})),
        lambda _: gateway,
        FakeTranscription(),
        MagicMock(),
        logger=make_logger(),
        interactions=lambda: service,
    )
    messages = tuple(
        inbound(index, text='yes').model_copy(
            update={'interaction_id': asked.id, 'interaction_choice_index': 0},
        )
        for index, asked in enumerate((first, second), 1)
    )
    await processor.process(channel(), messages)
    assert [request.policy.agent for request in turns.requests] == [
        'scout',
        'concierge',
    ]


async def test_mailbox_does_not_repeat_a_claimed_continuation() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    asked = interaction().model_copy(
        update={'status': 'consumed', 'agent': 'concierge'},
    )
    service.get.return_value = asked
    gateway = FakeGateway()
    processor = TelegramTurnProcessor(
        FakeTurns(),
        FakeIdentities(frozenset({'77'})),
        lambda _: gateway,
        FakeTranscription(),
        MagicMock(),
        logger=make_logger(),
        interactions=lambda: service,
    )
    message = inbound(1, text='Yes').model_copy(
        update={'interaction_id': asked.id, 'interaction_choice_index': 0},
    )
    request = await processor._request(channel(), gateway, (message,))
    assert not request.prompts
    assert request.policy.agent == 'scout'


@pytest.mark.parametrize('chat_turn', [True, False])
@pytest.mark.parametrize('press', [True, False])
async def test_answer_without_agent_reaches_the_chat_only_for_pushed_messages(
    press: bool,
    chat_turn: bool,
) -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    answered = interaction().model_copy(
        update={
            'agent': None,
            'chat_turn': chat_turn,
            'response': InteractionResponse(index=0, value='yes', via='button'),
            'status': 'resolved',
        },
    )
    service.get.return_value = answered
    service.match.return_value = answered
    gateway = FakeGateway()
    processor = TelegramTurnProcessor(
        FakeTurns(),
        FakeIdentities(frozenset({'77'})),
        lambda _: gateway,
        FakeTranscription(),
        MagicMock(),
        logger=make_logger(),
        interactions=lambda: service,
    )
    message = inbound(1, text='Yes please')
    if press:
        message = message.model_copy(
            update={'interaction_id': answered.id, 'interaction_choice_index': 0},
        )
    request = await processor._request(channel(), gateway, (message,))
    if not chat_turn:
        # NOTE: a script reads the answer with GET; the chat gets no turn for it
        assert not request.prompts
        return
    assert request.policy.agent == 'scout'
    assert request.prompts[0].text == (
        '[Answer to "Continue?": Yes]' if press else 'Yes please'
    )


async def test_a_queue_failure_returns_an_error_without_acknowledging_the_press() -> (
    None
):
    steps = Mock()
    steps.actor.handle = AsyncMock(side_effect=ConnectionError('the chat is lost'))
    steps.service = AsyncMock(spec=InteractionServiceContract)
    steps.service.resolve.side_effect = ConnectionError('queue unavailable')
    steps.gateway = AsyncMock(spec=ChannelGatewayContract)
    identities = AsyncMock(spec=IdentityResolutionServiceContract)
    identities.resolve.return_value = None
    supervisor = TaskSupervisor(logger=make_logger())
    handler = TelegramMessageHandler(
        HuginnConfig(sections={'channels': ChannelConfigList({'primary': channel()})}),
        make_redis(set()),
        Mock(gateway=Mock(return_value=steps.gateway)),
        FakeClock(),
        steps.actor,
        supervisor,
        logger=make_logger(),
        identities=lambda: identities,
        interactions=lambda: steps.service,
    )
    card = uuid4()
    from app.core.exceptions import InternalServerError

    with pytest.raises(InternalServerError):
        await handler.handle(
            InboundMessage(
                channel='primary',
                chat='42',
                event='1',
                id='7',
                kind='telegram',
                text='x',
                user='person',
                callback_query_id='query',
                interaction_id=card,
                interaction_choice_index=0,
            ),
        )
    steps.gateway.answer_callback.assert_not_awaited()
    steps.service.give_up.assert_not_awaited()
    steps.gateway.abandon.assert_not_awaited()
