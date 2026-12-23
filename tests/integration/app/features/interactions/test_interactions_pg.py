import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select

from app.contracts.channels import (
    DECISION_DONE,
    ChannelNotifierContract,
    MessageNotSentError,
    SentMessage,
)
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.core.config.registry import HuginnConfig
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventRecord,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import AnonymousPrincipal, LinkedPrincipal, User
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.approvals import ApprovalService
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import (
    ActionProposal,
    Choice,
    Interaction,
    InteractionSpec,
    ResponseInput,
)
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.services import InteractionService
from app.features.interactions.sources.sqlalchemy import InteractionApprovalRecord
from app.features.runs.locals import LocalRuns
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.router import RouterContract
from lib.temporal import ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.conversation_events import start_card
from tests.helpers.http_api import make_config
from tests.helpers.logging import make_logger
from tests.helpers.message_http import bound_key

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
async def setup(
    database_url: str,
) -> AsyncIterator[
    tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock]
]:
    database = DatabaseManager({None: database_url})
    account = uuid4()
    clock = FakeClock()
    notifier = AsyncMock(spec=ChannelNotifierContract)

    def sent(*_args: object, **_kwargs: object) -> SentMessage:
        return SentMessage(external_id=uuid4().hex)

    notifier.notify.side_effect = sent
    # NOTE: API answers require an agent the runner accepts; tests that run turns swap it
    idle = AsyncMock(spec=ScheduledTurnContract)
    idle.accepts = lambda _: True
    service = InteractionService(
        lambda: database,
        GUIDManager(),
        clock,
        lambda: notifier,
        turns=lambda: idle,
        logger=make_logger(),
        anchors=InteractionAnchorService(GUIDManager(), clock),
    )
    async with database.transaction() as session:
        session.add(
            UserRecord(
                id=account,
                handle=account.hex,
                display_name='Person',
                created_at=clock.now(),
                updated_at=clock.now(),
            ),
        )
    try:
        yield service, database, account, notifier, clock
    finally:
        await service.dispose()
        async with database.transaction() as session:
            await session.execute(
                delete(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.approver_account_id == account,
                ),
            )
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.chat_id == str(account),
                ),
            )
            await session.execute(delete(UserRecord).where(UserRecord.id == account))
        await database.dispose()


async def question(
    service: InteractionService,
    account: UUID,
    **updates: str | bool | int | tuple[str, ...] | None,
) -> Interaction:
    spec = InteractionSpec(
        kind='ask_user',
        prompt='Continue?',
        account=account,
        agent='scout',
        choices=(Choice(label='Yes', value='yes'), Choice(label='No', value='no')),
    )
    interaction, sent = await service.create(
        'assistant',
        str(account),
        InteractionSpec.model_validate({**spec.model_dump(), **updates}),
    )
    assert sent
    return interaction


async def test_atomic_first_answer_and_keyboard(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, _clock = setup
    interaction = await question(service, account)
    results = await asyncio.gather(
        *(
            service.resolve(
                interaction.id,
                account,
                ResponseInput(index=0),
                channel='assistant',
                chat=str(account),
                via='button',
            )
            for _ in range(8)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Interaction) for result in results) == 1
    assert sum(isinstance(result, InteractionRefusedError) for result in results) == 7
    with pytest.raises(InteractionRefusedError, match='already answered'):
        await service.resolve(
            interaction.id,
            account,
            ResponseInput(index=1),
            channel='assistant',
            chat=str(account),
        )
    locked = notifier.set_actions.call_args.args[3]
    assert locked[0].label == '✓ Yes'
    assert locked[0].value == DECISION_DONE
    resolved = await service.get(interaction.id)
    assert resolved.resolved_by_account_id == account
    assert resolved.response is not None
    assert resolved.response.value == 'yes'
    await start_card(_database, resolved, account)
    assert (await service.get(resolved.id)).status == 'consumed'


async def test_ownership_expiry_cancellation_and_supersession(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, clock = setup
    first = await question(service, account)
    for answerer in (None, uuid4()):
        with pytest.raises(InteractionRefusedError):
            await service.resolve(
                first.id,
                answerer,
                ResponseInput(index=0),
                channel='assistant',
                chat=str(account),
            )
    second = await question(service, account, expires_in_s=1)
    assert (await service.get(first.id)).status == 'cancelled'
    with pytest.raises(InteractionRefusedError, match='cancelled'):
        await service.resolve(
            first.id,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(account),
        )
    clock.advance(timedelta(seconds=1))
    with pytest.raises(InteractionRefusedError, match='expired'):
        await service.resolve(
            second.id,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(account),
        )
    await service.sweep()
    assert (await service.get(second.id)).status == 'expired'
    assert notifier.set_actions.call_args.args[3][0].label == '⌛ Expired'
    third = await question(service, account)
    await service.cancel('assistant', str(account))
    assert (await service.get(third.id)).status == 'cancelled'


async def test_get_wait_wakes_across_service_instances(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, account, _notifier, clock = setup
    interaction = await question(service, account, agent=None)
    reader = InteractionService(
        lambda: database,
        GUIDManager(),
        clock,
        lambda: None,
        logger=make_logger(),
        anchors=InteractionAnchorService(GUIDManager(), clock),
    )
    waiting = asyncio.create_task(reader.get(interaction.id, 30))
    await asyncio.sleep(0.05)
    resolved = await service.resolve(
        interaction.id,
        account,
        ResponseInput(text='because'),
        channel='assistant',
        chat=str(account),
    )
    async with asyncio.timeout(1):
        assert (await waiting).status == 'resolved'
    assert (await service.get(resolved.id)).status == 'resolved'
    pending = await question(service, account)
    assert (await service.get(pending.id, 0.01)).status == 'pending'
    from app.core.exceptions import InvalidRequestError

    with pytest.raises(InvalidRequestError):
        await service.get(pending.id, 31)


async def test_http_creation_authorization_continuation_and_push(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    from app.features.agents.contracts import (
        TranscriptServiceContract,
        TurnServiceContract,
    )
    from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList
    from app.features.conversations.delivery_worker import DeliveryWorker
    from app.features.messages.event_schemas import EventReceipt
    from app.features.messages.events import EventHTTP
    from lib.redis import RedisContract
    from tests.helpers.http_api import StreamingTurns
    from tests.helpers.redis import FakeClient, make_redis

    service, database, account, notifier, _clock = setup
    identities = AsyncMock(spec=IdentityResolutionServiceContract)
    identities.resolve.return_value = LinkedPrincipal(
        user_id=account,
        external_identity_id=uuid4(),
        handle=account.hex,
    )
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.enabled = lambda: True
    turns.accepts = lambda _: True
    started = asyncio.Event()

    async def run(*args: object) -> bool:
        origin = args[4]
        assert isinstance(origin, RunOrigin)
        assert origin.interaction_id is not None
        execution = await start_card(
            database,
            await service.get(origin.interaction_id),
            account,
        )
        assert execution.run_id is not None
        await LocalRuns(database, GUIDManager(), ClockManager()).finish(
            execution.run_id,
            'succeeded',
        )
        started.set()
        return True

    turns.run.side_effect = run
    service.turns = lambda: turns
    application = build()
    configured_key = bound_key()
    assert configured_key.messages is not None
    key = configured_key.model_copy(
        update={
            'messages': configured_key.messages.model_copy(
                update={'chat': str(account)},
            ),
        },
    )
    config = make_config(key)
    config.sections[CHANNELS.key] = ChannelConfigList(
        {'assistant': ChannelConfig(kind='telegram')},
    )
    with (
        application.use(DatabaseContract, database),
        application.use(HuginnConfig, config),
        application.use(TurnServiceContract, StreamingTurns()),
        application.use(
            TranscriptServiceContract,
            AsyncMock(spec=TranscriptServiceContract),
        ),
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(InteractionServiceContract, service),
        application.use(ChannelNotifierContract, notifier),
        application.use(IdentityResolutionServiceContract, identities),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app),
            base_url='http://huginn',
            headers={'Authorization': 'Bearer web-key', 'X-Huginn-User': 'person'},
        ) as client:
            identities.find_by_handle.return_value = User(
                id=account,
                handle=account.hex,
                display_name='Person',
            )
            body = {
                'kind': 'ask_user',
                'prompt': 'Why?',
                'agent': 'scout',
                'account': account.hex,
            }
            created = await client.post(
                '/v1/interactions',
                json=body,
                headers={'Idempotency-Key': account.hex},
            )
            assert created.status_code == 201, created.text
            identifier = created.json()['id']
            repeated = await client.post(
                '/v1/interactions',
                json=body,
                headers={'Idempotency-Key': account.hex},
            )
            assert repeated.status_code == 200
            assert repeated.json()['id'] == identifier
            mismatch = await client.post(
                '/v1/interactions',
                json={**body, 'prompt': 'Changed'},
                headers={'Idempotency-Key': account.hex},
            )
            assert mismatch.status_code == 422
            assert (
                await client.post(
                    '/v1/interactions',
                    json={**body, 'chat': 'elsewhere'},
                )
            ).status_code == 403
            identities.resolve.return_value = AnonymousPrincipal(
                provider='http',
                realm='web',
                external_user_id='unlinked',
            )
            assert (
                await client.put(
                    f'/v1/interactions/{identifier}/answer',
                    json={'text': 'yes'},
                )
            ).status_code == 409
            turns.run.assert_not_awaited()
            identities.resolve.return_value = LinkedPrincipal(
                user_id=account,
                external_identity_id=uuid4(),
                handle=account.hex,
            )
            identities.resolve.return_value = LinkedPrincipal(
                user_id=uuid4(),
                external_identity_id=uuid4(),
                handle='other',
            )
            refused = await client.put(
                f'/v1/interactions/{identifier}/answer',
                json={'text': 'yes'},
            )
            assert refused.status_code == 409
            turns.run.assert_not_awaited()
            identities.resolve.return_value = LinkedPrincipal(
                user_id=account,
                external_identity_id=uuid4(),
                handle=account.hex,
            )
            assert (
                await client.get(f'/v1/interactions/{identifier}?wait=31')
            ).status_code == 422
            waiting = asyncio.create_task(
                client.get(f'/v1/interactions/{identifier}?wait=30'),
            )
            await asyncio.sleep(0.05)
            answered = await client.put(
                f'/v1/interactions/{identifier}/answer',
                json={'text': 'yes'},
            )
            assert answered.status_code == 200, answered.text
            assert answered.json()['status'] == 'resolved'
            async with asyncio.timeout(1):
                polled = await waiting
            assert polled.status_code == 200
            assert polled.json()['status'] != 'pending'

            async with asyncio.timeout(1):
                await started.wait()
            assert (await service.get(UUID(identifier))).status == 'consumed'
            turns.run.assert_awaited_once()
            replayed_answer = await client.put(
                f'/v1/interactions/{identifier}/answer',
                json={'text': 'yes'},
            )
            assert replayed_answer.status_code == 200
            conflict = await client.put(
                f'/v1/interactions/{identifier}/answer',
                json={'text': 'different'},
            )
            assert conflict.status_code == 409
            turns.run.assert_awaited_once()
            assert turns.run.call_args.args[3] == '[Answer to "Why?": yes]'
            database.session_info['outbox_delivery'] = lambda channel: (
                channel == 'assistant'
            )
            for factory in database.session_makers.values():
                factory.configure(info=database.session_info)
            notifications = notifier.notify.await_count
            pushed = await client.post(
                '/v1/events',
                json={
                    'kind': 'card',
                    'text': 'Choose',
                    'actions': [{'kind': 'decision', 'label': 'Yes', 'value': 'yes'}],
                },
            )
            assert pushed.status_code == 201, pushed.text
            receipt = EventReceipt.model_validate(pushed.json())
            assert receipt.event.kind == 'card'
            assert receipt.event.interaction_id is not None
            assert receipt.receipt is not None
            assert receipt.receipt.delivery_status == 'pending'
            assert receipt.receipt.external_message_id is None
            assert notifier.notify.await_count == notifications
            send = AsyncMock(return_value=uuid4().hex)
            worker = DeliveryWorker(database, GUIDManager(), 'assistant', send)
            try:
                assert await worker.deliver_once()
                send.assert_awaited_once()
                assert send.await_args is not None
                keyboard = send.await_args.args[0].plan.payload['reply_markup'][
                    'inline_keyboard'
                ]
                pressed = keyboard[0][0]['callback_data']
                assert pressed == f'i:{receipt.event.interaction_id.hex}:0'
                # NOTE: event cards use the default agent; script interactions stay resolved.
                assert not (await service.get(UUID(identifier))).chat_turn
                assert (await service.get(receipt.event.interaction_id)).chat_turn
            finally:
                await worker.drain()
                await application.resolve(EventHTTP).dispose()


@pytest.mark.parametrize(
    ('text', 'reply', 'index', 'via'),
    [
        ('1', False, 0, 'number'),
        ('no', False, 1, 'text'),
        ('my own answer', True, None, 'text'),
    ],
)
async def test_text_answers_resolve_and_lock(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
    text: str,
    reply: bool,
    index: int | None,
    via: str,
) -> None:
    service, _database, account, notifier, _clock = setup
    asked = await question(service, account)
    assert (
        await service.match(
            'assistant',
            str(account),
            account,
            'unrelated topic',
            None,
            None,
        )
        is None
    )
    assert (await service.get(asked.id)).status == 'pending'
    answered = await service.match(
        'assistant',
        str(account),
        account,
        text,
        asked.external_message_id if reply else None,
        None,
    )
    assert answered is not None
    assert answered.response is not None
    assert answered.response.index == index
    assert answered.response.via == via
    notifier.set_actions.assert_awaited_once()


async def test_supersession_during_delivery_locks_the_late_message(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, _clock = setup
    started, release = asyncio.Event(), asyncio.Event()
    first = True

    async def send(*_args: object, **_kwargs: object) -> SentMessage:
        nonlocal first
        if first:
            first = False
            started.set()
            await release.wait()
        return SentMessage(external_id=uuid4().hex)

    notifier.notify.side_effect = send
    async with asyncio.TaskGroup() as tasks:
        delayed = tasks.create_task(question(service, account))
        async with asyncio.timeout(1):
            await started.wait()
        current = await question(service, account)
        release.set()
    assert delayed.result().status == 'cancelled'
    assert (await service.get(current.id)).status == 'pending'
    assert notifier.set_actions.call_args.args[3][0].label == 'Cancelled'


async def test_channel_without_inline_buttons_keeps_question_for_reply(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, _clock = setup
    service.inline = lambda _: False
    asked, sent = await service.create(
        'assistant',
        str(account),
        InteractionSpec(kind='ask_user', prompt='Why?'),
    )
    assert asked.status == 'pending'
    assert not sent
    notifier.notify.assert_not_awaited()


@pytest.mark.parametrize('uncertain', [False, True])
async def test_failed_delivery_cancels_only_unsent_question(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
    uncertain: bool,
) -> None:
    from sqlalchemy import select

    from app.contracts.channels import (
        MessageDeliveryUncertainError,
        MessageNotSentError,
    )
    from app.features.interactions.sources.sqlalchemy import InteractionRecord

    service, database, account, notifier, _clock = setup
    existing = await question(service, account)
    error = MessageDeliveryUncertainError if uncertain else MessageNotSentError
    notifier.notify.side_effect = error('failed')
    with pytest.raises(error):
        await service.create(
            'assistant',
            str(account),
            InteractionSpec(
                kind='options',
                prompt='Failed delivery',
                choices=(Choice(label='Yes', value='yes'),),
            ),
        )
    async with database.session() as session:
        record = await session.scalar(
            select(InteractionRecord)
            .join(
                ConversationRecord,
                ConversationRecord.id == InteractionRecord.chat_id,
            )
            .where(
                ConversationRecord.chat_id == str(account),
                InteractionRecord.prompt == 'Failed delivery',
            ),
        )
        assert record is not None
        assert record.status == ('pending' if uncertain else 'cancelled')
    assert (await service.get(existing.id)).status == 'pending'


async def test_pending_reads_and_cancel_do_not_create_a_conversation(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, _account, _notifier, _clock = setup
    chat = uuid4().hex
    assert await service.pending('assistant', chat) == ()
    await service.cancel('assistant', chat)
    async with database.session() as session:
        assert await service.anchors.conversation_id(session, 'assistant', chat) is None


async def test_two_sweepers_queue_without_consuming_and_start_the_answer_once(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, account, notifier, clock = setup
    asked = await question(service, account)
    await service.resolve(
        asked.id,
        account,
        ResponseInput(index=0),
        channel='assistant',
        chat=str(account),
    )
    runner = AsyncMock(spec=ScheduledTurnContract)
    runner.accepts = lambda _: True
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(*_args: object) -> bool:
        started.set()
        await release.wait()
        return False

    runner.run.side_effect = blocked
    service.turns = lambda: runner
    replica = InteractionService(
        lambda: database,
        GUIDManager(),
        clock,
        lambda: notifier,
        anchors=service.anchors,
        turns=lambda: runner,
        logger=make_logger(),
    )
    clock.advance(timedelta(minutes=6))
    try:
        await asyncio.gather(service.sweep(), replica.sweep())
        async with asyncio.timeout(1):
            await started.wait()
        assert runner.run.await_count == 2
        assert (await service.get(asked.id)).status == 'resolved'
        release.set()
        await asyncio.gather(*service._tasks, *replica._tasks)
        restored = await service.get(asked.id)
        assert restored.status == 'resolved'
        assert restored.consumed_at is None
        runner.run.reset_mock()
        executions = []

        async def execute(*args: object) -> bool:
            try:
                execution = await start_card(
                    database,
                    await service.get(asked.id),
                    account,
                )
            except ValueError as error:
                if str(error) != 'Interaction execution has already started':
                    raise
                return False
            executions.append(execution)
            assert execution.run_id is not None
            await LocalRuns(database, GUIDManager(), ClockManager()).finish(
                execution.run_id,
                'succeeded',
            )
            return True

        runner.run.side_effect = execute
        await asyncio.gather(service.sweep(), replica.sweep())
        await asyncio.gather(*service._tasks, *replica._tasks)
        assert len(executions) == 1
        assert (await service.get(asked.id)).status == 'consumed'
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventRecord)
                    .where(
                        EventRecord.kind == 'answer',
                        EventRecord.interaction_id == asked.id,
                    ),
                )
                == 1
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(AgentRunRecord)
                    .where(AgentRunRecord.interaction_id == asked.id),
                )
                == 1
            )
        origin = runner.run.call_args.args[4]
        assert origin.account == str(account)
    finally:
        release.set()
        await replica.dispose()


async def test_only_an_explicit_button_can_authorize_a_proposal(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, account, _notifier, clock = setup
    proposal = ActionProposal(
        account=account,
        prompt='Publish report 42?',
        payload={'report': 42},
    )
    interaction, sent = await service.create('assistant', str(account), proposal)
    assert sent
    assert interaction.kind == 'propose_action'
    assert 'payload' not in interaction.model_dump()
    assert [choice.value for choice in interaction.choices] == ['approve', 'reject']
    for text in ('1', 'Approve'):
        assert (
            await service.match(
                'assistant',
                str(account),
                account,
                text,
                None,
                None,
            )
            is None
        )
    for actor, via in ((uuid4(), 'button'), (account, 'api'), (account, 'number')):
        with pytest.raises(InteractionRefusedError):
            await service.resolve(
                interaction.id,
                actor,
                ResponseInput(index=0),
                channel='assistant',
                chat=str(account),
                via=via,
            )
    resolved = await service.resolve(
        interaction.id,
        account,
        ResponseInput(index=0),
        channel='assistant',
        chat=str(account),
        via='button',
    )
    assert resolved.status == 'resolved'
    approvals = ApprovalService(database, clock, GUIDManager())
    token = await approvals.issue(interaction.id, account, proposal.payload)
    assert token is not None
    assert await approvals.consume(interaction.id, account, proposal.payload, token)
    assert (await service.get(interaction.id)).status == 'consumed'


async def test_proposals_require_a_channel_with_buttons(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _, account, notifier, _ = setup
    service.inline = lambda _: False
    proposal = ActionProposal(account=account, prompt='Send?', payload={'report': 42})
    with pytest.raises(MessageNotSentError):
        await service.create('assistant', str(account), proposal)
    notifier.notify.assert_not_awaited()
    assert not await service.pending('assistant', str(account))


async def test_an_answer_continues_under_the_asking_turns_denials(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _, account, _, _ = setup
    runner = AsyncMock(spec=ScheduledTurnContract)
    runner.accepts = lambda _: True
    runner.run.return_value = True
    service.turns = lambda: runner
    asked = await question(
        service,
        account,
        denied_tools=('mcp__mail__send',),
        participants=('a', 'b'),
    )
    resolved = await service.resolve(
        asked.id,
        account,
        ResponseInput(index=0),
        channel='assistant',
        chat=str(account),
    )

    await service.continue_turn(resolved, None)
    await asyncio.gather(*service._tasks)

    origin = runner.run.call_args.args[4]
    assert origin.denied_tools == ('mcp__mail__send',)
    assert set(origin.participants) == {'a', 'b'}
