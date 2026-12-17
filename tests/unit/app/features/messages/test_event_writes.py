import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts.notices import Notice
from app.features.messages.event_reply import RunStreamReply
from app.features.messages.event_schemas import CreateEvent, EventReceipt


@pytest.mark.parametrize(
    'field',
    ['author', 'api_key', 'account_id', 'agent_run_id', 'occurred_at'],
)
def test_create_event_rejects_credential_identity_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        CreateEvent.model_validate({'text': 'hi', field: 'forged'})


def test_respond_is_message_only_and_cards_require_decisions() -> None:
    with pytest.raises(ValidationError):
        CreateEvent(kind='card', text='Question?', respond=True)
    with pytest.raises(ValidationError):
        CreateEvent(kind='card', text='Question?')


async def test_parent_reply_emits_native_notices_and_terminal_frames() -> None:
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    run = uuid4()
    reply = RunStreamReply(stream, run, 'http:web')
    await reply.on_routed('scout')
    await reply.on_text('answer')
    await reply.on_tool('websearch', 'started')
    await reply.on_tool('websearch', 'finished')
    await reply.on_notice(Notice(code='runner_handover'))
    await reply.finish()
    calls = stream.append.await_args_list
    assert [call.args[2][0].event for call in calls] == [
        'routed',
        'delta',
        'tool',
        'tool',
        'notice',
        'done',
    ]
    assert all(call.args[0] == str(run) for call in calls)
    assert calls[-1].args[3] == 'done'
    await reply.close()


def saved_receipt() -> EventReceipt:
    from app.features.messages.conversation_schemas import EventView
    from tests.helpers.clock import FakeClock

    return EventReceipt(
        event=EventView(
            id=uuid4(),
            conversation_id=uuid4(),
            seq=1,
            kind='message',
            author='service',
            author_name='service:web',
            occurred_at=FakeClock().now(),
            created_at=FakeClock().now(),
            target_id=None,
            reply_to_id=None,
            run_id=None,
            interaction_id=None,
            content={'text': 'accepted'},
        ),
    )


@pytest.mark.parametrize(
    ('method', 'suffix', 'body', 'operation'),
    [
        ('post', '', {'text': 'input'}, 'create'),
        ('get', '/root', None, 'get'),
        ('post', '/root/revisions', {'text': 'changed'}, 'revision'),
        ('put', '/root/retraction', None, 'retraction'),
        ('put', '/root/reaction', {'emoji': '👍'}, 'reaction'),
        ('delete', '/root/reaction', None, 'reaction'),
        ('put', '/interaction/cancellation', {'label': 'Done'}, 'cancellation'),
    ],
)
async def test_event_routes_require_auth_and_dispatch_the_new_contract(
    method: str,
    suffix: str,
    body: dict[str, str] | None,
    operation: str,
) -> None:
    import httpx2
    from fastapi import FastAPI

    from app.core.config.registry import HuginnConfig
    from app.features.messages.events import EventHTTP
    from bin.server import build
    from lib.router import RouterContract
    from tests.helpers.http_api import api_key, make_config

    application = build()
    events = AsyncMock(spec=EventHTTP)
    receipt = saved_receipt()
    events.create.return_value = (receipt, False)
    events.get.return_value = receipt
    events.mutate.return_value = (receipt, False)
    path = '/v1/events' + suffix.replace('root', str(receipt.event.id))
    if suffix.startswith('/interaction'):
        path = f'/v1/interactions/{receipt.event.id}/cancellation'
    with (
        application.use(EventHTTP, events),
        application.use(HuginnConfig, make_config(api_key())),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url='http://huginn',
        ) as client:
            denied = await client.request(method, path, json=body)
            assert denied.status_code == 401
            response = await client.request(
                method,
                path,
                json=body,
                headers={'Authorization': 'Bearer web-key', 'Idempotency-Key': 'once'},
            )
            assert response.status_code == (201 if method == 'post' else 200), (
                response.text
            )
            assert response.json() == receipt.model_dump(mode='json')
            assert response.headers['Cache-Control'] == 'no-store'
            if operation in {'create', 'revision'}:
                assert response.headers['Location'] == f'/v1/events/{receipt.event.id}'
                mock = events.create if operation == 'create' else events.mutate
                mock.return_value = (receipt, True)
                repeated = await client.request(
                    method,
                    path,
                    json=body,
                    headers={'Authorization': 'Bearer web-key'},
                )
                assert repeated.status_code == 200
            if operation not in {'create', 'get'}:
                assert events.mutate.await_args.args[2] == operation
            invalid = await client.request(
                method,
                path,
                json=body,
                headers={
                    'Authorization': 'Bearer web-key',
                    'Idempotency-Key': 'with space',
                },
            )
            assert invalid.status_code == (200 if operation == 'get' else 422)


async def test_replayed_answer_does_not_start_a_second_continuation() -> None:
    from app.contracts.auth import ApiClient
    from app.features.identities.entities import LinkedPrincipal
    from app.features.interactions.entities import ResponseInput
    from app.features.messages.interactions import InteractionHTTP
    from tests.unit.app.features.interactions.test_tools import interaction

    service = MagicMock()
    resolved = interaction().model_copy(update={'status': 'consumed', 'agent': None})
    service.get = AsyncMock(return_value=resolved)
    service.resolve_once = AsyncMock(return_value=(resolved, True))
    service.continue_turn = AsyncMock()
    identities = MagicMock()
    identities.resolve = AsyncMock(
        return_value=LinkedPrincipal(
            user_id=uuid4(),
            external_identity_id=uuid4(),
            handle='alice',
        ),
    )
    http = InteractionHTTP(service, identities, MagicMock())
    from app.contracts.auth import ApiMessageTarget

    caller = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        agent='scout',
        asserted_user='alice',
        messages=ApiMessageTarget(resolved.channel, resolved.chat),
    )
    assert await http.respond(resolved.id, ResponseInput(index=0), caller) == resolved
    service.continue_turn.assert_not_awaited()


@pytest.mark.parametrize('ending', ['cancelled', 'failed'])
async def test_native_terminal_frames_are_emitted_once(ending: str) -> None:
    from typing import cast

    from app.contracts.channels import TurnEnding

    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'web')
    await reply.unfinished(cast(TurnEnding, ending))
    await reply.finish()
    await reply.finish()
    stream.append.assert_awaited_once()
    assert stream.append.await_args is not None
    assert stream.append.await_args.args[3] == (
        'cancelled' if ending == 'cancelled' else 'error'
    )


async def test_delegated_progress_is_forwarded_without_retrying_committed_child_frames() -> (
    None
):
    from app.contracts.runs import RunFrame, RunOrigin
    from app.features.runs.entities import Run
    from app.features.runs.services import RunService

    parent, child = uuid4(), uuid4()
    stream = MagicMock()
    stream.append = AsyncMock(
        side_effect=[2, RuntimeError('parent stream unavailable')],
    )
    service = object.__new__(RunService)
    service.stream = lambda: stream
    service.logger = MagicMock()
    run = MagicMock(spec=Run)
    run.id, run.kind, run.origin_channel = child, 'turn', 'web'
    run.origin_scope = RunOrigin(
        agent='scout',
        actor='service:web',
        channel='web',
        chat='one',
        run_id=parent,
    )
    frames = [
        RunFrame(event='progress', data={'text': 'working'}),
        RunFrame(event='delta', data={'text': 'fragment'}),
    ]
    assert await service._show(run, frames) == 2
    assert stream.append.await_args is not None
    forwarded = stream.append.await_args.args
    assert forwarded[0] == str(parent)
    assert [frame.event for frame in forwarded[2]] == ['progress', 'delta']
    assert forwarded[2][0].data['child_run'] == str(child)


def test_revisions_apply_the_same_choice_limits_as_new_cards() -> None:
    from app.contracts.channels import ActionButton
    from app.features.messages.event_schemas import Revision

    with pytest.raises(ValidationError):
        Revision(
            actions=tuple(
                ActionButton(label='Yes', kind='decision', value=str(index))
                for index in range(11)
            ),
        )


async def test_unreadable_attachment_only_event_is_rejected_before_planning() -> None:
    from app.contracts.auth import ApiClient
    from app.features.messages.event_auth import EventPrincipal
    from app.features.messages.events import EventHTTP
    from app.features.messages.exceptions import InvalidAttachmentError
    from app.features.messages.schemas import AttachmentInput

    service = object.__new__(EventHTTP)
    service.intake = MagicMock()
    service.intake.take = AsyncMock(return_value=())
    service.turns = MagicMock()
    service.turns.plan = AsyncMock()
    service.database = MagicMock()
    body = CreateEvent(
        attachments=(AttachmentInput(data='T2dnUyB2b2ljZQ=='),),
        respond=True,
    )
    with pytest.raises(InvalidAttachmentError, match=r'nothing.*could be read'):
        await service._create(
            body,
            EventPrincipal(ApiClient(key='web', agents=frozenset({'scout'}))),
            'namespace',
            None,
            'fingerprint',
            'web',
            'c-1',
            {'author': 'service'},
            None,
            None,
        )
    service.turns.plan.assert_not_awaited()
    service.database.transaction.assert_not_called()


@pytest.mark.parametrize('text', ['你好', 'one\ntwo'])
async def test_run_text_keeps_unicode_and_multiline_content_in_one_frame(
    text: str,
) -> None:
    from app.contracts.runs import RunStreamSnapshot
    from app.features.messages.runs import RunStream
    from app.features.messages.store import RedisReplayStore
    from tests.helpers.http_api import events
    from tests.helpers.logging import make_logger

    store = MagicMock(spec=RedisReplayStore)
    store.read = AsyncMock(
        return_value=RunStreamSnapshot('running', True, 0, (), epoch='epoch'),
    )
    store.append = AsyncMock(return_value=1)
    reply = RunStreamReply(RunStream(store, make_logger()), uuid4(), 'web')
    await reply.on_text(text)
    assert store.append.await_args is not None
    frame = store.append.await_args.args[2]
    assert frame.count('\n\n') == 1
    assert events(frame) == [('delta', json.dumps({'text': text}, ensure_ascii=False))]
    assert '\\u4f60' not in frame
