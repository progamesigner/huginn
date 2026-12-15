from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import SentMessage
from app.features.agents.contracts import TranscriptServiceContract
from app.features.conversations.entities import PUSHED_AGENT
from app.features.interactions.contracts import InteractionServiceContract
from app.features.messages.interactions import CreateInteraction, InteractionHTTP
from app.features.messages.push import PushMessages
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import PushMessageRequest
from lib.guid import GUIDManager
from tests.helpers.logging import make_logger
from tests.unit.app.features.interactions.test_tools import interaction

_CLIENT = ApiClient(
    key='sleipnir_urd',
    agents=frozenset({'scout'}),
    messages=ApiMessageTarget(channel='primary', chat='42'),
)


def _sender(transcripts: AsyncMock) -> tuple[PushMessages, AsyncMock]:
    notifier = AsyncMock()
    notifier.notify.return_value = SentMessage(external_id='628')
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    anchors = AsyncMock()
    anchors.record.return_value = uuid4()
    sender = PushMessages(
        notifier,
        anchors,
        GUIDManager(),
        store,
        transcripts=lambda: transcripts,
        logger=make_logger(),
    )
    return sender, store


@pytest.mark.parametrize(
    ('body', 'agent', 'answer'),
    [
        (
            {'text': '提醒：更新開源專案授權'},
            PUSHED_AGENT,
            '[Pushed by sleipnir_urd]\n提醒：更新開源專案授權',
        ),
        (
            {'text': 'Digest', 'agent': 'scout', 'context': {'job': 'journal'}},
            'scout',
            '[Pushed by sleipnir_urd · job=journal]\nDigest',
        ),
        (
            {'text': 'token 123', 'sensitive': True, 'context': {'job': 'otp'}},
            PUSHED_AGENT,
            '[Pushed by sleipnir_urd · job=otp]',
        ),
    ],
)
async def test_a_push_joins_the_conversation_history(
    body: dict[str, object],
    agent: str,
    answer: str,
) -> None:
    transcripts = AsyncMock(spec=TranscriptServiceContract)
    sender, _ = _sender(transcripts)

    await sender.send(PushMessageRequest.model_validate(body), _CLIENT, None)

    transcripts.record.assert_awaited_once_with('primary', '42', agent, (), answer)


async def test_a_push_survives_a_failed_history_write() -> None:
    transcripts = AsyncMock(spec=TranscriptServiceContract)
    transcripts.record.side_effect = RuntimeError('database down')
    sender, store = _sender(transcripts)

    receipt, replayed = await sender.send(
        PushMessageRequest(text='hello'),
        _CLIENT,
        'key',
    )

    assert not replayed
    assert receipt.external_message_id == '628'
    store.finish.assert_awaited_once()
    store.forget.assert_not_awaited()


async def test_an_api_card_joins_the_conversation_history() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    card = interaction().model_copy(
        update={'agent': None, 'anchor_id': uuid4(), 'status': 'pending'},
    )
    service.create.return_value = (card, True)
    transcripts = AsyncMock(spec=TranscriptServiceContract)
    endpoint = InteractionHTTP(
        service,
        AsyncMock(),
        AsyncMock(spec=PushStore),
        transcripts=lambda: transcripts,
        logger=make_logger(),
    )

    await endpoint.create(
        CreateInteraction(
            kind='ask_user',
            prompt='今晚的日記',
            context={'job': 'journal'},
        ),
        _CLIENT,
        None,
    )

    transcripts.record.assert_awaited_once_with(
        'primary',
        '42',
        PUSHED_AGENT,
        (),
        '[Pushed by sleipnir_urd · job=journal]\n今晚的日記',
    )
