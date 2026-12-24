import ast
import asyncio
import inspect
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import (
    ChannelError,
    ChannelNotifierContract,
    MessageDeliveryUncertainError,
    MessageNotSentError,
    MessageOptions,
)
from app.contracts.runs import RunClaim, RunOrigin, ScheduledTurnContract
from app.features.agents.entities import TurnScope
from app.features.conversations.contracts import (
    InteractionAnchorServiceContract,
)
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.interactions import services
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import InteractionSpec
from app.features.interactions.exceptions import InteractionNotFoundError
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.services import InteractionService
from app.features.messages.interactions import CreateInteraction, InteractionHTTP
from app.features.messages.push_store import PushStore
from app.features.tools.interactions.tool import AskUserTool
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.interactions.test_tools import interaction


def service(
    notifier: AsyncMock | None = None,
    turns: AsyncMock | None = None,
) -> InteractionService:
    return InteractionService(
        lambda: MagicMock(spec=DatabaseContract),
        GUIDManager(),
        FakeClock(),
        lambda: notifier,
        turns=lambda: turns,
        anchors=AsyncMock(spec=InteractionAnchorServiceContract),
        logger=make_logger(),
    )


async def test_continuation_returns_before_agent_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    started, release = asyncio.Event(), asyncio.Event()

    async def run(*_args: object) -> bool:
        started.set()
        await release.wait()
        return True

    turns.run.side_effect = run
    instance = service(turns=turns)
    consumed = interaction().model_copy(update={'status': 'resolved'})
    request = asyncio.create_task(instance.continue_turn(consumed, None))
    try:
        async with asyncio.timeout(1):
            await started.wait()
        assert request.done(), 'respond must return while the agent is still running'
        assert request.result() == consumed
    finally:
        release.set()
        await request
        await instance.dispose()


async def test_dispose_cancels_detached_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    started, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(*_args: object) -> bool:
        started.set()
        try:
            await release.wait()
        finally:
            stopped.set()
        return True

    turns.run.side_effect = run
    instance = service(turns=turns)
    consumed = interaction().model_copy(update={'status': 'resolved'})
    request = asyncio.create_task(instance.continue_turn(consumed, None))
    try:
        async with asyncio.timeout(1):
            await started.wait()
        await instance.dispose()
        assert stopped.is_set()
    finally:
        release.set()
        await request
        await instance.dispose()


@pytest.mark.parametrize(
    'error_type',
    [ChannelError, MessageNotSentError, MessageDeliveryUncertainError],
)
@pytest.mark.parametrize('worker', [False, True])
async def test_send_failure_propagates_and_only_definite_failure_cancels(
    error_type: type[Exception],
    worker: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.notify.side_effect = error_type('delivery failed')
    instance = service(notifier=notifier)
    database = MagicMock(spec=DatabaseContract)
    monkeypatch.setattr(instance, 'database', lambda: database)
    asked = interaction()
    monkeypatch.setattr(
        InteractionRepository,
        'create',
        AsyncMock(return_value=(asked, ())),
    )
    cancelled = AsyncMock()
    monkeypatch.setattr(InteractionRepository, 'cancel_one', cancelled, raising=False)
    with pytest.raises(error_type, match='delivery failed'):
        await instance.create(
            'primary',
            '42',
            InteractionSpec(
                kind='ask_user',
                prompt='Why?',
                account=uuid4() if worker else None,
                run_claim=RunClaim(run=uuid4(), number=2) if worker else None,
                worker_attempt=1 if worker else None,
            ),
        )
    if error_type is MessageDeliveryUncertainError:
        cancelled.assert_not_awaited()
    else:
        cancelled.assert_awaited_once_with(
            asked.id,
            FakeClock().now(),
            delivery_failed=worker,
        )


@pytest.mark.parametrize(
    'error_type',
    [ChannelError, MessageNotSentError, MessageDeliveryUncertainError],
)
async def test_http_failure_releases_only_definite_reservation(
    error_type: type[Exception],
) -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.side_effect = error_type('delivery failed')
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    client = ApiClient(
        key='web',
        agents=frozenset({'scout'}),
        messages=ApiMessageTarget(channel='primary', chat='42'),
    )
    endpoint = InteractionHTTP(
        interactions,
        AsyncMock(spec=IdentityResolutionServiceContract),
        store,
    )
    with pytest.raises(error_type):
        await endpoint.create(
            CreateInteraction(kind='ask_user', prompt='Why?'),
            client,
            'job',
        )
    store.finish.assert_not_awaited()
    if error_type is MessageDeliveryUncertainError:
        store.forget.assert_not_awaited()
    else:
        store.forget.assert_awaited_once_with(
            'interactions:web',
            'job',
        )


@pytest.mark.parametrize(
    'error_type',
    [ChannelError, MessageNotSentError, MessageDeliveryUncertainError],
)
async def test_tools_report_delivery_failure_without_numbered_fallback(
    error_type: type[Exception],
) -> None:
    interactions = AsyncMock(spec=InteractionServiceContract)
    interactions.create.side_effect = error_type('delivery failed')
    result = await AskUserTool(
        interactions,
        TurnScope(actor='person', agent='scout', channel='primary', chat='42'),
    ).invoke('{"question":"Why?"}')
    assert isinstance(result, str)
    assert 'Could not send' in result
    assert 'numbered' not in result


@pytest.mark.parametrize('cancel', [False, True])
async def test_pending_operations_query_by_conversation_without_loading_history(
    cancel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchors = AsyncMock(spec=InteractionAnchorServiceContract)
    conversation = uuid4()
    lookup = AsyncMock(return_value=conversation)
    monkeypatch.setattr(anchors, 'conversation_id', lookup, raising=False)
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = []
    repository = InteractionRepository(session, GUIDManager(), anchors)
    monkeypatch.setattr(
        'app.features.interactions.repositories.lock_chats',
        AsyncMock(),
    )
    if cancel:
        assert await repository.cancel('primary', '42', FakeClock().now()) == ()
    else:
        assert await repository.pending('primary', '42') == ()
    anchors.prepare.assert_not_awaited()
    anchors.find.assert_not_awaited()
    lookup.assert_awaited_once_with(session, 'primary', '42')
    statement = session.scalars.call_args.args[0].compile(dialect=postgresql.dialect())
    assert 'interaction.chat_id =' in str(statement)
    assert 'interaction.status =' in str(statement)
    assert conversation in statement.params.values()
    assert 'pending' in statement.params.values()


async def test_supersede_checks_only_pending_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchors = AsyncMock(spec=InteractionAnchorServiceContract)
    anchors.prepare.return_value = uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = []
    session.add = MagicMock()
    repository = InteractionRepository(session, GUIDManager(), anchors)
    monkeypatch.setattr(repository, 'get', AsyncMock(return_value=interaction()))
    monkeypatch.setattr(
        'app.features.interactions.repositories.bind_conversation',
        AsyncMock(return_value=SimpleNamespace(id=uuid4(), thread_key='')),
    )
    monkeypatch.setattr(
        'app.features.interactions.repositories.EventRepository.append',
        AsyncMock(return_value=[SimpleNamespace(id=uuid4())]),
    )
    await repository.create(
        'primary',
        '42',
        InteractionSpec(kind='ask_user', prompt='Why?', agent='scout'),
        FakeClock().now(),
        FakeClock().now(),
    )
    anchors.find.assert_not_awaited()
    statement = (
        session.scalars.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    )
    assert str(statement).startswith('SELECT')
    assert 'interaction.chat_id =' in str(statement)
    assert 'pending' in statement.params.values()


def test_not_found_error_is_imported_at_module_scope() -> None:
    assert services.InteractionNotFoundError is InteractionNotFoundError


def test_run_origin_config_precedes_fields() -> None:
    node = ast.parse(inspect.getsource(RunOrigin)).body[0]
    assert isinstance(node, ast.ClassDef)
    first = node.body[0]
    assert isinstance(first, ast.Assign)
    assert isinstance(first.targets[0], ast.Name)
    assert first.targets[0].id == 'model_config'


def test_only_configured_telegram_chats_support_inline_delivery() -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList
    from app.features.channels.telegram import notifier
    from tests.unit.app.features.channels.telegram.test_turn_processor import channel

    capabilities = notifier.TelegramCapabilities(
        HuginnConfig(sections={'channels': ChannelConfigList({'primary': channel()})}),
    )
    assert capabilities.capabilities('primary').inline_buttons
    assert not capabilities.capabilities('http:web').inline_buttons


async def test_api_answer_for_an_unavailable_agent_is_refused_before_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.exceptions import InvalidRequestError
    from app.features.interactions.entities import ResponseInput

    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: False
    instance = service(turns=turns)
    monkeypatch.setattr(instance, '_get', AsyncMock(return_value=interaction()))
    recorded = AsyncMock()
    monkeypatch.setattr(InteractionRepository, 'resolve_once', recorded)
    with pytest.raises(InvalidRequestError, match='unavailable'):
        await instance.resolve(
            interaction().id,
            uuid4(),
            ResponseInput(index=0),
            channel='primary',
            chat='42',
        )
    recorded.assert_not_awaited()


@pytest.mark.parametrize(
    ('update', 'recorded'),
    [
        ({'agent': None}, True),
        ({'agent': 'scout'}, False),
        ({'agent': None, 'chat_turn': True}, False),
        ({'agent': None, 'agent_run_id': uuid4()}, True),
    ],
)
async def test_an_agentless_card_answer_joins_the_conversation_history(
    monkeypatch: pytest.MonkeyPatch,
    update: dict[str, object],
    recorded: bool,
) -> None:
    from app.features.interactions.entities import InteractionResponse, ResponseInput

    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    instance = service(turns=turns)
    card = interaction().model_copy(update={'prompt': '今晚的日記', **update})
    account = uuid4()
    monkeypatch.setattr(instance, '_get', AsyncMock(return_value=card))
    answered = card.model_copy(
        update={
            'status': 'resolved',
            'response': InteractionResponse(text='有點低', via='text'),
        },
    )
    monkeypatch.setattr(
        InteractionRepository,
        'resolve_once',
        AsyncMock(return_value=(answered, False)),
    )
    monkeypatch.setattr(instance, 'lock', AsyncMock())
    answer_event = AsyncMock()
    monkeypatch.setattr(instance, '_answer_event', answer_event)

    await instance.resolve(
        card.id,
        account,
        ResponseInput(text='有點低'),
        channel='primary',
        chat='42',
        via='text',
    )

    if recorded:
        answer_event.assert_awaited_once()
        assert answer_event.call_args.args[1:] == (answered, account)
    else:
        answer_event.assert_not_awaited()


async def test_replacement_locks_conversations_before_old_interaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifier = AsyncMock(spec=ChannelNotifierContract)
    instance = service(notifier=notifier)
    session = AsyncMock(spec=AsyncSession)
    database = MagicMock(spec=DatabaseContract)

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        yield cast(AsyncSession, session)

    database.transaction = transaction
    instance.database = lambda: database
    previous = interaction().model_copy(
        update={'chat_id': uuid4(), 'conversation_id': uuid4()},
    )
    anchors = AsyncMock(spec=InteractionAnchorServiceContract)
    anchors.prepare.return_value = previous.chat_id
    instance.anchors = anchors
    repository = AsyncMock(spec=InteractionRepository)
    timeline = []

    async def get(identifier: object, *, for_update: bool = False) -> object:
        if for_update:
            timeline.append('interaction')
        return previous

    async def bind(*args: object, **kwargs: object) -> object:
        timeline.append('conversation')
        return SimpleNamespace(id=previous.conversation_id)

    repository.get.side_effect = get
    repository.create.return_value = (interaction(), ())
    binder = AsyncMock(side_effect=bind)
    monkeypatch.setattr(services, 'bind_conversation', binder, raising=False)
    monkeypatch.setattr(
        services,
        'InteractionRepository',
        MagicMock(return_value=repository),
    )
    mappings = AsyncMock()
    mappings.lookup.return_value = SimpleNamespace(event_id=uuid4())
    monkeypatch.setattr(
        services,
        'DeliveryRepository',
        MagicMock(return_value=mappings),
    )
    outbox = AsyncMock()
    monkeypatch.setattr(services, 'OutboxService', MagicMock(return_value=outbox))
    await instance.replace_message(
        previous.channel,
        previous.chat,
        'external:42',
        previous.id,
        InteractionSpec(kind='ask_user', prompt='Replacement?'),
        'Replacement?',
        MessageOptions(),
    )
    assert 'conversation' in timeline
    assert timeline.index('conversation') < timeline.index('interaction')
    assert any(
        call.kwargs.get('conversation_id') == previous.conversation_id
        for call in binder.call_args_list
    )


@pytest.mark.parametrize(
    ('code', 'label'),
    [('label.cancelled', 'Cancelled'), ('label.expired', '⌛ Expired')],
)
async def test_builtin_lock_keeps_a_nonempty_fallback_label_and_semantic_code(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    label: str,
) -> None:
    notifier = AsyncMock(spec=ChannelNotifierContract)
    instance = service(notifier=notifier)
    session = AsyncMock(spec=AsyncSession)
    database = MagicMock(spec=DatabaseContract)

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        yield cast(AsyncSession, session)

    database.transaction = transaction
    instance.database = lambda: database
    current = interaction().model_copy(update={'external_message_id': '42'})
    repository = AsyncMock(spec=InteractionRepository)
    repository.get.return_value = current
    monkeypatch.setattr(
        services,
        'InteractionRepository',
        MagicMock(return_value=repository),
    )
    instance._bind = AsyncMock()
    instance._revise = AsyncMock(return_value=uuid4())
    await instance.lock(current, '', label_code=code)
    assert notifier.set_actions.call_args.args[3][0].label == label
    assert instance._revise.call_args.kwargs['action_labels'] == {
        '0': {'code': code, 'chosen': False},
    }


async def test_edit_preserves_auto_handled_code_and_renders_fallback_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifier = AsyncMock(spec=ChannelNotifierContract)
    instance = service(notifier=notifier)
    session = AsyncMock(spec=AsyncSession)
    database = MagicMock(spec=DatabaseContract)

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        yield cast(AsyncSession, session)

    database.transaction = transaction
    instance.database = lambda: database
    current = interaction().model_copy(
        update={'status': 'cancelled', 'external_message_id': '42'},
    )
    repository = AsyncMock(spec=InteractionRepository)
    repository.get.return_value = current
    repository.amend_prompt.return_value = current
    monkeypatch.setattr(
        services,
        'InteractionRepository',
        MagicMock(return_value=repository),
    )
    instance._bind = AsyncMock()
    instance._revise = AsyncMock(return_value=uuid4())
    await instance.edit_message(
        current.id,
        'Updated',
        MessageOptions(),
        closed_label_code='label.auto_handled',
    )
    assert instance._revise.call_args.kwargs['action_labels'] == {
        '0': {'code': 'label.auto_handled'},
    }
    assert notifier.edit.call_args.args[4].actions[0].label == 'Handled automatically'
