import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.features.conversations.delivery import Delivery, DeliveryError
from app.features.conversations.delivery_worker import DeliveryWorker


def claim() -> Delivery:
    return Delivery(
        id=UUID(int=1),
        event_id=UUID(int=2),
        part=0,
        direction='out',
        channel='tg',
        external_chat_id='42',
        external_message_id=None,
        status='sending',
        claim_token=UUID(int=3),
        attempts=1,
        ambiguous_replays=0,
        next_attempt_at=None,
        sent_at=None,
        delivery={'operation': 'message', 'payload': {'text': 'hello'}},
    )


@pytest.fixture
def infrastructure() -> Iterator[tuple[MagicMock, MagicMock, AsyncMock]]:
    repository = MagicMock()
    for method in ('claim', 'complete', 'fail', 'release', 'expire_claim'):
        setattr(repository, method, AsyncMock())
    repository.claim.return_value = claim()
    in_transaction = False

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        nonlocal in_transaction
        in_transaction = True
        try:
            session = MagicMock()
            session.info = database.session_info
            yield session
        finally:
            in_transaction = False

    database = MagicMock()
    database.session_info = {}
    database.transaction.side_effect = transaction

    async def send(delivery: Delivery) -> str:
        assert not in_transaction
        assert delivery == claim()
        return '77'

    sender = AsyncMock(side_effect=send)
    with patch(
        'app.features.conversations.delivery_worker.DeliveryRepository',
        return_value=repository,
    ):
        yield repository, database, sender


async def test_worker_commits_claim_before_network_and_persists_result(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    assert await worker.deliver_once()
    repository.complete.assert_awaited_once_with(claim(), '77')
    assert database.transaction.call_count == 2


@pytest.mark.parametrize(
    'error',
    [
        httpx2.ConnectError('secret'),
        httpx2.ConnectTimeout('secret'),
        httpx2.PoolTimeout('secret'),
    ],
)
async def test_connect_and_pool_errors_are_definitely_not_sent(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    error: Exception,
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = error
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    failed = repository.fail.await_args.args[1]
    assert failed.retryable
    assert not failed.ambiguous
    assert 'secret' not in str(failed)


async def test_unknown_network_outcome_uses_ambiguity_allowance(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = httpx2.ReadTimeout('secret')
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    assert repository.fail.await_args.args[1].ambiguous


async def test_permanent_transport_failure_is_recorded(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = DeliveryError('Forbidden')
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    assert not repository.fail.await_args.args[1].retryable


async def test_shutdown_before_network_releases_claim(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    worker.stop()
    assert await worker.deliver_once()
    sender.assert_not_awaited()
    repository.release.assert_awaited_once_with(claim())


async def test_a_claim_whose_commit_answers_too_late_is_given_back(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    transaction = database.transaction.side_effect

    @asynccontextmanager
    async def late() -> AsyncGenerator[MagicMock]:
        async with transaction() as session:
            assert isinstance(session, MagicMock)
            yield session
        if not repository.release.await_count:
            raise TimeoutError

    database.transaction.side_effect = late
    with pytest.raises(TimeoutError):
        await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    sender.assert_not_awaited()
    repository.release.assert_awaited_once_with(claim())


async def test_cancel_after_send_started_keeps_sending_state_for_recovery(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    repository.release.assert_not_awaited()
    repository.expire_claim.assert_awaited_once_with(claim())
    repository.fail.assert_not_awaited()


async def test_create_without_receipt_stays_recoverable(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = None
    sender.return_value = None
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    repository.complete.assert_not_awaited()
    assert repository.fail.await_args.args[1].ambiguous


async def test_unexpected_payload_failure_is_permanent_and_does_not_leave_lease(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    sender.side_effect = KeyError('secret payload')
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    error = repository.fail.await_args.args[1]
    assert str(error) == 'KeyError'
    assert not error.retryable
    assert not error.ambiguous


@pytest.mark.parametrize('status', [400, 429, 503])
async def test_unwrapped_http_status_error_is_recorded(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    status: int,
) -> None:
    repository, database, sender = infrastructure
    response = httpx2.Response(
        status,
        request=httpx2.Request('POST', 'https://telegram.invalid'),
        json={'parameters': {'retry_after': 180}},
        headers={'Retry-After': '120'},
    )
    sender.side_effect = httpx2.HTTPStatusError(
        'secret',
        request=response.request,
        response=response,
    )
    await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    error = repository.fail.await_args.args[1]
    assert error.retryable == (status == 429)
    assert error.ambiguous == (status >= 500)
    if status == 429:
        assert error.retry_after == 180


@pytest.mark.parametrize('phase', ['claim', 'complete', 'fail'])
async def test_run_recovers_from_transaction_failure_and_delivers_next_iteration(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    phase: str,
) -> None:
    repository, database, sender = infrastructure
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    original = worker.deliver_once
    attempts = 0

    async def iteration() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            worker.stop()
            return True
        getattr(repository, phase).side_effect = RuntimeError('secret database error')
        if phase == 'fail':
            sender.side_effect = DeliveryError('refused')
        return await original()

    async def no_wait(awaitable: object, *_args: object, **_kwargs: object) -> None:
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise TimeoutError

    with (
        patch.object(worker, 'deliver_once', side_effect=iteration),
        patch(
            'app.features.conversations.delivery_worker.asyncio.wait_for',
            side_effect=no_wait,
        ),
    ):
        async with asyncio.timeout(3):
            await worker.run()
    assert attempts == 2


def test_diagnostic_keeps_safe_reason_and_frames_without_urls_or_locals() -> None:
    from app.features.conversations.delivery_worker import failure_diagnostic

    credential = 'private-local-value'
    try:
        raise RuntimeError(
            'connection failed https://api.telegram.org/bot123456:secret/sendMessage token=unsafe-value',
        )
    except RuntimeError as error:
        diagnostic = failure_diagnostic(error)
    serialized = str(diagnostic)
    assert 'connection failed' in serialized
    assert 'http' not in serialized
    assert 'unsafe-value' not in serialized
    assert credential not in serialized
    assert diagnostic['frames']
    assert diagnostic['error_type'] == 'RuntimeError'


@pytest.mark.parametrize('fails', [False, True])
async def test_delivery_notifies_receipts_after_terminal_transaction(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    fails: bool,
) -> None:
    repository, database, sender = infrastructure
    settled = AsyncMock()
    database.session_info['delivery_receipts'] = settled
    if fails:
        sender.side_effect = DeliveryError('Forbidden')
    assert await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    settled.assert_awaited_once()
    assert settled.call_args.args[1] == claim().event_id
    assert database.transaction.call_count == 3
    if fails:
        repository.fail.assert_awaited_once()
    else:
        repository.complete.assert_awaited_once()


async def test_worker_bounds_a_stuck_claim_before_network(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    original = asyncio.timeout
    cancelled = asyncio.Event()

    async def stuck(*args: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    repository.claim.side_effect = stuck
    with (
        patch(
            'app.features.conversations.delivery_worker.asyncio.timeout',
            side_effect=lambda seconds: original(0.01),
        ),
        pytest.raises(TimeoutError),
    ):
        await asyncio.wait_for(
            DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once(),
            1,
        )
    assert cancelled.is_set()
    sender.assert_not_awaited()


@pytest.mark.parametrize(
    'error',
    [
        TimeoutError('pool busy'),
        OperationalError(None, None, Exception('offline')),
        InterfaceError(None, None, Exception('offline')),
        DBAPIError(None, None, Exception('offline'), connection_invalidated=True),
    ],
)
@pytest.mark.parametrize('phase', ['complete', 'fail'])
async def test_outcome_timeout_retries_same_claim_without_sending_again(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    phase: str,
    error: Exception,
) -> None:
    repository, database, sender = infrastructure
    state = []
    calls = 0

    async def persist(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        assert args[0] == claim()
        if calls == 1:
            raise error
        state.append('sent' if phase == 'complete' else 'failed')

    getattr(repository, phase).side_effect = persist
    if phase == 'fail':
        sender.side_effect = DeliveryError('HTTP_400')
    with patch(
        'app.features.conversations.delivery_worker.asyncio.sleep',
        new=AsyncMock(),
    ):
        assert await DeliveryWorker(database, MagicMock(), 'tg', sender).deliver_once()
    sender.assert_awaited_once()
    assert calls == 2
    assert state == ['sent' if phase == 'complete' else 'failed']


async def test_cancelling_caller_does_not_cancel_outcome_persistence(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    entered, release = asyncio.Event(), asyncio.Event()
    state = []

    async def persist(*args: object) -> None:
        entered.set()
        await release.wait()
        state.append('sent')

    repository.complete.side_effect = persist
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    async with asyncio.timeout(2):
        caller = asyncio.create_task(worker.deliver_once())
        await entered.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert worker.settlements
        release.set()
        await worker.drain()
    sender.assert_awaited_once()
    assert state == ['sent']
    assert not worker.settlements


async def test_result_retry_expires_with_original_lease(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    from datetime import UTC, datetime, timedelta

    repository, database, sender = infrastructure
    repository.claim.return_value = claim().model_copy(
        update={'next_attempt_at': datetime.now(UTC) + timedelta(seconds=0.03)},
    )
    sender.side_effect = None
    sender.return_value = '77'
    repository.complete.side_effect = TimeoutError('still offline')
    repository.expire_claim = AsyncMock()
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    try:
        assert await asyncio.wait_for(worker.deliver_once(), 1)
        repository.expire_claim.assert_awaited_once_with(repository.claim.return_value)
        sender.assert_awaited_once()
    finally:
        pending = list(worker.settlements)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_drain_is_bounded_and_releases_sent_claim_for_recovery(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, database, sender = infrastructure
    entered = asyncio.Event()

    async def stuck(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    repository.complete.side_effect = stuck
    repository.expire_claim = AsyncMock()
    monkeypatch.setattr(
        'app.features.conversations.delivery_worker._DRAIN_TIMEOUT',
        0.05,
        raising=False,
    )
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    caller = asyncio.create_task(worker.deliver_once())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        await asyncio.wait_for(worker.drain(), 1)
        repository.expire_claim.assert_awaited_once_with(claim())
        repository.release.assert_not_awaited()
        sender.assert_awaited_once()
    finally:
        pending = list(worker.settlements)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_shutdown_during_send_expires_claim_without_resetting_attempts(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
) -> None:
    repository, database, sender = infrastructure
    entered = asyncio.Event()

    async def sending(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    sender.side_effect = sending
    repository.expire_claim = AsyncMock()
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    async with asyncio.timeout(1):
        task = asyncio.create_task(worker.deliver_once())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    repository.expire_claim.assert_awaited_once_with(claim())
    repository.release.assert_not_awaited()
    assert not worker.settlements


@pytest.mark.parametrize('operation', ['message', 'artifact'])
async def test_dispose_finishes_in_flight_send_without_replaying(
    infrastructure: tuple[MagicMock, MagicMock, AsyncMock],
    operation: str,
) -> None:
    from app.features.channels.telegram.outbox import TelegramOutbox
    from tests.helpers.clock import FakeClock

    repository, database, sender = infrastructure
    row = claim().model_copy(
        update={'delivery': {'operation': operation, 'payload': {'size': 128 * 1024}}},
    )
    repository.claim.return_value = row
    started, finish = asyncio.Event(), asyncio.Event()

    async def send(delivery: Delivery) -> str:
        started.set()
        await finish.wait()
        return '77'

    async def complete(delivery: Delivery, external: str) -> None:
        nonlocal row
        row = delivery.model_copy(
            update={'status': 'sent', 'external_message_id': external},
        )

    sender.side_effect = send
    repository.complete.side_effect = complete
    worker = DeliveryWorker(database, MagicMock(), 'tg', sender)
    outbox = TelegramOutbox(*(MagicMock() for _ in range(6)), clock=FakeClock())
    outbox.workers['tg'] = worker
    task = asyncio.create_task(worker.run())
    outbox.tasks = [task]
    cleanup = [task]
    try:
        async with asyncio.timeout(1):
            await started.wait()
            with patch(
                'app.features.channels.telegram.outbox.asyncio.wait',
                wraps=asyncio.wait,
            ) as wait:
                shutdown = asyncio.create_task(outbox.dispose())
                cleanup.append(shutdown)
                await worker.stopping.wait()
                await asyncio.sleep(0)
                assert not task.done()
                assert task.cancelling() == 0
                assert not shutdown.done()
                finish.set()
                await shutdown
            assert (
                wait.call_args_list[0].kwargs['timeout']
                == (61 if operation == 'artifact' else 90) + 10
            )
        assert row.status == 'sent'
        assert row.external_message_id == '77'
        sender.assert_awaited_once()
        repository.complete.assert_awaited_once()
        repository.expire_claim.assert_not_awaited()
        repository.release.assert_not_awaited()
        assert not task.cancelled()
    finally:
        finish.set()
        for pending in cleanup:
            pending.cancel()
        await asyncio.gather(*cleanup, return_exceptions=True)
