from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import InterfaceError

from app.features.channels.telegram.config import TelegramChannelConfig
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.conversations.delivery import DeliveryError
from tests.helpers.clock import FakeClock
from tests.unit.app.features.conversations.test_delivery_worker import claim


async def test_receipt_only_polls_its_event_and_uses_operation_budget() -> None:
    row = claim().model_copy(
        update={
            'status': 'pending',
            'delivery': {'operation': 'artifact', 'payload': {'size': 128 * 1024}},
        },
    )
    repository = MagicMock()
    repository.receipt_queue = AsyncMock(return_value=(row,))
    repository.for_event = AsyncMock(
        side_effect=[
            (row,),
            (row.model_copy(update={'status': 'sent', 'external_message_id': '7'}),),
        ],
    )
    database = MagicMock()

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database.session = session
    outbox = TelegramOutbox(
        MagicMock(),
        lambda: database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        clock=FakeClock(),
    )
    outbox.worker = MagicMock(side_effect=AssertionError('receipt must never claim'))
    with (
        patch(
            'app.features.channels.telegram.outbox.DeliveryRepository',
            return_value=repository,
        ),
        patch('app.features.channels.telegram.outbox.asyncio.sleep', new=AsyncMock()),
    ):
        import asyncio

        with patch(
            'app.features.channels.telegram.outbox.asyncio.timeout',
            wraps=asyncio.timeout,
        ) as deadline:
            sent = await outbox.receipt('tg', row.event_id)
    deadline.assert_called_once_with(61)
    assert sent is not None
    assert sent.external_id == '7'
    assert all(
        call.args == (row.event_id,) for call in repository.for_event.call_args_list
    )
    outbox.worker.assert_not_called()


def test_only_outbox_notifier_is_bound() -> None:
    from app.contracts.channels import ChannelNotifierContract
    from app.core.config.registry import HuginnConfig
    from app.features.channels.telegram import notifier
    from app.features.channels.telegram.notifier import OutboxNotifier
    from bin.server import build

    application = build()
    with application.use(HuginnConfig, HuginnConfig(sections={})):
        assert isinstance(application.resolve(ChannelNotifierContract), OutboxNotifier)
    assert not hasattr(notifier, 'TelegramNotifier')


async def test_receipt_cancellation_never_claims_or_cancels_delivery() -> None:
    import asyncio

    import pytest

    row = claim()
    repository = MagicMock()
    repository.receipt_queue = AsyncMock(return_value=(row,))
    repository.for_event = AsyncMock(return_value=(row,))
    database = MagicMock()

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database.session = session
    outbox = TelegramOutbox(
        MagicMock(),
        lambda: database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        clock=FakeClock(),
    )
    outbox.worker = MagicMock(side_effect=AssertionError('receipt must never claim'))
    paused = asyncio.Event()

    async def pause(delay: float) -> None:
        paused.set()
        await asyncio.Event().wait()

    with (
        patch(
            'app.features.channels.telegram.outbox.DeliveryRepository',
            return_value=repository,
        ),
        patch('app.features.channels.telegram.outbox.asyncio.sleep', side_effect=pause),
    ):
        task = asyncio.create_task(outbox.receipt('tg', row.event_id))
        try:
            await asyncio.wait_for(paused.wait(), 1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    outbox.worker.assert_not_called()
    repository.claim.assert_not_called()


@pytest.mark.parametrize('state', ['pending', 'sending'])
async def test_receipt_accounts_for_queue_backoff_and_exponentially_polls(
    state: str,
) -> None:
    from datetime import timedelta
    from uuid import uuid4

    now = FakeClock().now()
    row = claim().model_copy(update={'status': 'pending', 'next_attempt_at': None})
    older = row.model_copy(
        update={
            'id': uuid4(),
            'event_id': uuid4(),
            'status': state,
            'next_attempt_at': now + timedelta(seconds=40),
        },
    )
    repository = MagicMock()
    repository.receipt_queue = AsyncMock(return_value=(older, row))
    repository.for_event = AsyncMock(
        side_effect=[
            (row,),
            *((row,) for _ in range(6)),
            (row.model_copy(update={'status': 'sent', 'external_message_id': '7'}),),
        ],
    )
    database = MagicMock()

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database.session = session
    outbox = TelegramOutbox(
        MagicMock(),
        lambda: database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        clock=FakeClock(),
    )
    import asyncio

    with (
        patch(
            'app.features.channels.telegram.outbox.DeliveryRepository',
            return_value=repository,
        ),
        patch(
            'app.features.channels.telegram.outbox.asyncio.sleep',
            new=AsyncMock(),
        ) as sleep,
        patch(
            'app.features.channels.telegram.outbox.asyncio.timeout',
            wraps=asyncio.timeout,
        ) as timeout,
    ):
        await outbox.receipt('tg', row.event_id)
    budget = timeout.call_args.args[0]
    assert 219 < budget <= 220
    assert [call.args[0] for call in sleep.call_args_list] == [0.1, 0.2, 0.4, 0.8, 1, 1]


async def test_receipt_extends_deadline_when_predecessor_enters_backoff() -> None:
    import asyncio
    from datetime import timedelta
    from uuid import uuid4

    row = claim().model_copy(update={'status': 'pending', 'next_attempt_at': None})
    older = row.model_copy(update={'id': uuid4(), 'event_id': uuid4()})
    backed_off = older.model_copy(
        update={
            'attempts': 1,
            'next_attempt_at': FakeClock().now() + timedelta(seconds=40),
        },
    )
    repository = MagicMock()
    repository.receipt_queue = AsyncMock(side_effect=[(older, row), (backed_off, row)])
    repository.for_event = AsyncMock(
        side_effect=[
            (row,),
            (row,),
            (row.model_copy(update={'status': 'sent', 'external_message_id': '7'}),),
        ],
    )
    database = MagicMock()

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database.session = session
    outbox = TelegramOutbox(
        MagicMock(),
        lambda: database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        clock=FakeClock(),
    )
    deadline = asyncio.timeout(60)
    with (
        patch(
            'app.features.channels.telegram.outbox.DeliveryRepository',
            return_value=repository,
        ),
        patch('app.features.channels.telegram.outbox.asyncio.sleep', new=AsyncMock()),
        patch(
            'app.features.channels.telegram.outbox.asyncio.timeout',
            return_value=deadline,
        ),
        patch.object(deadline, 'reschedule', wraps=deadline.reschedule) as reschedule,
    ):
        await outbox.receipt('tg', row.event_id)
    assert reschedule.call_count == 2
    assert reschedule.call_args.args[0] - asyncio.get_running_loop().time() > 99


@pytest.mark.parametrize('operation', ['edit', 'delete', 'actions'])
async def test_mutation_receipt_is_bounded_to_five_seconds(operation: str) -> None:
    import asyncio
    from uuid import uuid4

    from app.contracts.channels import MessageDeliveryUncertainError, MessageOptions
    from app.features.channels.telegram.notifier import OutboxNotifier

    event = uuid4()
    outbox = MagicMock()
    outbox.service.return_value.mutate = AsyncMock(return_value=event)
    outbox.receipt = AsyncMock(side_effect=lambda *args: None)

    async def blocked(*args: object) -> None:
        await asyncio.Event().wait()

    outbox.receipt.side_effect = blocked
    notifier = OutboxNotifier(MagicMock(), outbox)

    async def invoke() -> None:
        if operation == 'edit':
            await notifier.edit('tg', '42', '7', 'updated', MessageOptions())
        elif operation == 'delete':
            await notifier.delete('tg', '42', '7')
        else:
            await notifier.set_actions('tg', '42', '7', ())

    with (
        patch(
            'app.features.channels.telegram.notifier._mutation_deadline',
            side_effect=lambda delay: asyncio.timeout(0),
        ) as deadline,
        pytest.raises(MessageDeliveryUncertainError),
    ):
        await invoke()
    deadline.assert_called_once_with(5)
    outbox.service.return_value.mutate.assert_awaited_once()


def test_receipt_budget_tracks_injected_clock() -> None:
    from datetime import timedelta

    clock = FakeClock()
    row = claim().model_copy(
        update={
            'next_attempt_at': clock.now() + timedelta(seconds=40),
        },
    )
    outbox = TelegramOutbox(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        clock=clock,
    )
    assert outbox._receipt_budget((row,)) == 130
    clock.advance(timedelta(seconds=35))
    assert outbox._receipt_budget((row,)) == 95


async def test_receipt_watchdog_bounds_initial_wait_without_clock_advancement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from uuid import uuid4

    from app.contracts.channels import MessageDeliveryUncertainError

    outbox = TelegramOutbox(*(MagicMock() for _ in range(6)), clock=FakeClock())
    cancelled = asyncio.Event()

    async def blocked(*args: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    outbox._receipt = AsyncMock(side_effect=blocked)
    monkeypatch.setattr(
        'app.features.channels.telegram.outbox._RECEIPT_WAIT_LIMIT',
        0.01,
    )
    with pytest.raises(MessageDeliveryUncertainError):
        await asyncio.wait_for(outbox.receipt('tg', uuid4()), 1)
    assert cancelled.is_set()


async def test_dispose_cancels_only_workers_still_running_after_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    outbox = TelegramOutbox(*(MagicMock() for _ in range(6)), clock=FakeClock())
    cancelled = asyncio.Event()

    async def running() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    worker = MagicMock()
    worker.drain = AsyncMock()
    worker.send_timeout_s = 0
    monkeypatch.setattr('app.features.channels.telegram.outbox._SHUTDOWN_MARGIN', 0.01)
    outbox.workers['tg'] = worker
    task = asyncio.create_task(running())
    outbox.tasks = [task]
    await asyncio.sleep(0)
    try:
        await asyncio.wait_for(outbox.dispose(), 0.2)
        assert cancelled.is_set()
        worker.stop.assert_called_once()
        worker.drain.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    'error',
    [TimeoutError(), InterfaceError(None, None, Exception('connection is closed'))],
)
@pytest.mark.parametrize('failing', ['prepare', 'load', 'send'])
async def test_only_a_failure_before_telegram_is_called_may_be_sent_again(
    failing: str,
    error: Exception,
) -> None:
    config, database, blobs, repository, transport = (MagicMock() for _ in range(5))
    config.section.return_value.root = {
        'tg': TelegramChannelConfig(
            kind='telegram',
            token=SecretStr('token'),
            secret_token=SecretStr('secret'),
            agent='helper',
        ),
    }

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database.session = session
    repository.prepare = AsyncMock(return_value={'blob': str(uuid4())})
    blobs.load = AsyncMock(
        return_value=MagicMock(kind='document', mime='text/plain', size=1, data=b'x'),
    )
    transport.send = AsyncMock(return_value='7')
    step = {
        'prepare': repository.prepare,
        'load': blobs.load,
        'send': transport.send,
    }[failing]
    step.side_effect = error
    outbox = TelegramOutbox(
        lambda: config,
        lambda: database,
        MagicMock(),
        lambda: blobs,
        MagicMock(),
        transport,
        clock=FakeClock(),
    )
    delivery = claim().model_copy(
        update={'delivery': {'operation': 'artifact', 'payload': {}}},
    )

    with (
        patch(
            'app.features.channels.telegram.outbox.DeliveryRepository',
            return_value=repository,
        ),
        pytest.raises((DeliveryError, TimeoutError, InterfaceError)) as failure,
    ):
        await outbox.send(delivery)

    if failing == 'send':
        assert failure.value is error
    else:
        assert isinstance(failure.value, DeliveryError)
        assert failure.value.retryable
        assert not failure.value.ambiguous
        transport.send.assert_not_awaited()
