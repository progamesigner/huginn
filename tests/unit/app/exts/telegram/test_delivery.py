import json

import httpx2
import pytest
from pydantic import JsonValue

from app.contracts.channels import MessageDeliveryUncertainError, MessageOptions
from app.exts.telegram.delivery import TelegramDeliveryTransport, plan_text
from tests.helpers.http import MockHTTP
from tests.unit.app.exts.telegram.test_clients import _BASE_URL, make_client


async def test_minimal_success_receipt_is_mapped_without_full_message_validation(
    http: MockHTTP,
) -> None:
    route = http.post(f'{_BASE_URL}/sendMessage').mock(
        return_value=httpx2.Response(
            200,
            json={'ok': True, 'result': {'message_id': 7}},
        ),
    )
    sender = TelegramDeliveryTransport(make_client(http))
    assert (
        await sender.send(
            'message',
            {'chat_id': '42', 'text': 'hello'},
            request_timeout_s=30,
        )
        == '7'
    )
    assert route.call_count == 1


@pytest.mark.parametrize(
    'response',
    [
        {'ok': True, 'result': {}},
        {'ok': True, 'result': {'message_id': False}},
        {'malformed': True},
    ],
)
async def test_receipt_parsing_after_acceptance_is_ambiguous(
    http: MockHTTP,
    response: dict[str, JsonValue],
) -> None:
    route = http.post(f'{_BASE_URL}/sendMessage').mock(
        return_value=httpx2.Response(200, json=response),
    )
    with pytest.raises(MessageDeliveryUncertainError):
        await TelegramDeliveryTransport(make_client(http)).send(
            'message',
            {'chat_id': '42', 'text': 'hello'},
            request_timeout_s=30,
        )
    assert route.call_count == 1


async def test_entity_rejection_falls_back_once_and_reply_can_be_missing(
    http: MockHTTP,
) -> None:
    responses = iter(
        [
            httpx2.Response(400, json={'description': 'bad entity'}),
            httpx2.Response(200, json={'ok': True, 'result': {'message_id': 9}}),
        ],
    )
    route = http.post(f'{_BASE_URL}/sendMessage').mock(
        side_effect=lambda request: next(responses),
    )
    sender = TelegramDeliveryTransport(make_client(http))
    assert (
        await sender.send(
            'message',
            {
                'chat_id': '42',
                'text': 'hello',
                'entities': [{'type': 'bold', 'offset': 0, 'length': 5}],
                'reply_parameters': {
                    'message_id': 3,
                    'allow_sending_without_reply': True,
                },
            },
            request_timeout_s=30,
        )
        == '9'
    )
    assert route.call_count == 2
    assert 'entities' not in json.loads(route.calls.last.request.content)


def test_plans_are_lossless_and_fixed_with_buttons_on_last_part() -> None:
    from app.contracts.channels import ActionButton

    plans = plan_text(
        'x' * 5000,
        MessageOptions(
            actions=(
                ActionButton(label='Docs', kind='link', value='https://example.com'),
            ),
        ),
    )
    assert ''.join(str(plan['payload']['text']) for plan in plans) == 'x' * 5000
    assert 'reply_markup' not in plans[0]['payload']
    assert 'reply_markup' in plans[-1]['payload']


@pytest.mark.parametrize(
    ('operation', 'method'),
    [
        ('edit', 'editMessageText'),
        ('actions', 'editMessageReplyMarkup'),
        ('delete', 'deleteMessage'),
        ('reaction', 'setMessageReaction'),
    ],
)
async def test_visible_mutations_use_delivery_transport_once(
    http: MockHTTP,
    operation: str,
    method: str,
) -> None:
    route = http.post(f'{_BASE_URL}/{method}').mock(
        return_value=httpx2.Response(200, json={'ok': True, 'result': True}),
    )
    payload = dict[str, JsonValue]({'chat_id': '42', 'message_id': '7'})
    assert (
        await TelegramDeliveryTransport(make_client(http)).send(
            operation,
            payload,
            request_timeout_s=5,
        )
        is None
    )
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == payload


@pytest.mark.parametrize(
    ('kind', 'mime', 'method', 'field'),
    [
        ('image', 'image/png', 'sendPhoto', 'photo'),
        ('audio', 'audio/mpeg', 'sendAudio', 'audio'),
        ('audio', 'audio/ogg', 'sendVoice', 'voice'),
        ('document', 'text/plain', 'sendDocument', 'document'),
        ('video', 'video/mp4', 'sendVideo', 'video'),
    ],
)
async def test_artifact_uploads_stay_in_delivery_transport(
    http: MockHTTP,
    kind: str,
    mime: str,
    method: str,
    field: str,
) -> None:
    from uuid import uuid4

    from app.contracts.channels import ReplyArtifact

    artifact = ReplyArtifact.model_validate(
        {
            'blob': str(uuid4()),
            'kind': kind,
            'mime': mime,
            'size': 4,
            'data': b'data',
            'name': 'file',
        },
    )
    route = http.post(f'{_BASE_URL}/{method}').mock(
        return_value=httpx2.Response(
            200,
            json={'ok': True, 'result': {'message_id': 7}},
        ),
    )
    assert (
        await TelegramDeliveryTransport(make_client(http)).send(
            'artifact',
            {'chat_id': '42'},
            artifact=artifact,
            request_timeout_s=30,
        )
        == '7'
    )
    assert route.call_count == 1
    assert f'name="{field}"'.encode() in route.calls.last.request.content


async def test_a_stalled_connect_times_out_before_the_delivery_deadline(
    http: MockHTTP,
) -> None:
    route = http.post(f'{_BASE_URL}/sendMessage').mock(
        return_value=httpx2.Response(
            200,
            json={'ok': True, 'result': {'message_id': 7}},
        ),
    )
    await TelegramDeliveryTransport(make_client(http)).send(
        'message',
        {'chat_id': '42', 'text': 'hello'},
        request_timeout_s=90,
    )
    timeout = route.calls.last.request.extensions['timeout']
    assert timeout['connect'] == 10
    assert timeout['read'] == 90


@pytest.mark.parametrize(
    ('operation', 'method'),
    [('message', 'sendMessage'), ('artifact', 'sendDocument')],
)
async def test_a_missing_topic_is_final_and_never_falls_back_to_the_chat(
    http: MockHTTP,
    operation: str,
    method: str,
) -> None:
    from uuid import uuid4

    from app.contracts.channels import MessageNotSentError, ReplyArtifact

    route = http.post(f'{_BASE_URL}/{method}').mock(
        return_value=httpx2.Response(
            400,
            json={
                'ok': False,
                'error_code': 400,
                'description': 'Bad Request: message thread not found',
            },
        ),
    )
    entities = list[JsonValue]([{'type': 'bold', 'offset': 0, 'length': 2}])
    text = dict[str, JsonValue]({'text': 'hi', 'entities': entities})
    with pytest.raises(MessageNotSentError, match='ThreadNotFound'):
        await TelegramDeliveryTransport(make_client(http)).send(
            operation,
            {
                'chat_id': '42',
                'message_thread_id': 9,
                **(text if operation == 'message' else {}),
            },
            artifact=ReplyArtifact(
                blob=str(uuid4()),
                kind='document',
                mime='text/plain',
                size=4,
                data=b'data',
                name='file',
            )
            if operation == 'artifact'
            else None,
            request_timeout_s=5,
        )
    assert route.call_count == 1
    assert b'message_thread_id' in route.calls.last.request.content
