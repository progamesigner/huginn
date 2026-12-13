from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.runs import ScheduledTurnContract
from app.features.interactions.entities import InteractionResponse
from app.features.interactions.repositories import InteractionRepository
from tests.unit.app.features.interactions.test_services import service
from tests.unit.app.features.interactions.test_tools import interaction


@pytest.mark.parametrize('raises', [False, True])
async def test_unrun_continuation_restores_answer(
    raises: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.run.return_value = False
    if raises:
        turns.run.side_effect = RuntimeError('failed')
    instance = service(turns=turns)
    restored = AsyncMock()
    monkeypatch.setattr(instance, '_restore', restored, raising=False)
    consumed = interaction().model_copy(
        update={'status': 'consumed', 'consumed_at': instance.clock.now()},
    )
    await instance._continue_turn(turns, 'scout', consumed, None)
    restored.assert_awaited_once_with(consumed)


async def test_sweep_retries_old_answer_with_answerer_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.features.identities.contracts import IdentityResolutionServiceContract
    from app.features.identities.entities import User

    instance = service()
    instance.database = lambda: MagicMock()
    account = uuid4()
    identities = AsyncMock(spec=IdentityResolutionServiceContract)
    identities.find_by_id.return_value = User(
        id=account,
        handle='person',
        display_name='Person',
        memory_scope='scope',
    )
    monkeypatch.setattr(instance, 'identities', lambda: identities, raising=False)
    asked = interaction().model_copy(
        update={
            'status': 'resolved',
            'resolved_at': instance.clock.now() - timedelta(seconds=61),
            'resolved_by_account_id': account,
            'response': InteractionResponse(index=0, value='yes', via='api'),
        },
    )
    ready = AsyncMock(return_value=(asked,))
    monkeypatch.setattr(InteractionRepository, 'retryable', ready, raising=False)
    monkeypatch.setattr(InteractionRepository, 'expire', AsyncMock(return_value=()))
    resumed = AsyncMock()
    monkeypatch.setattr(instance, 'continue_turn', resumed)
    await instance.sweep()
    # NOTE: a turn that keeps failing is retried for ten minutes, not forever
    ready.assert_awaited_once_with(
        instance.clock.now() - timedelta(minutes=10),
        instance.clock.now() - timedelta(seconds=60),
    )
    resumed.assert_awaited_once()
    assert resumed.call_args.args[0] == asked
    origin = resumed.call_args.args[1]
    assert origin.account == str(account)
    assert origin.memory_scope == 'scope'


async def test_atomic_consume_refuses_an_already_claimed_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.features.conversations.contracts import InteractionAnchorServiceContract
    from app.features.interactions.exceptions import InteractionRefusedError
    from lib.guid import GUIDManager

    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    repository = InteractionRepository(
        session,
        GUIDManager(),
        AsyncMock(spec=InteractionAnchorServiceContract),
    )
    monkeypatch.setattr(
        repository,
        'get',
        AsyncMock(return_value=interaction().model_copy(update={'status': 'consumed'})),
    )
    with pytest.raises(InteractionRefusedError):
        await repository.consume(uuid4(), service().clock.now())


async def test_shutdown_restores_a_continuation_cancelled_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    instance = service(turns=turns)
    consumed = interaction().model_copy(
        update={'status': 'consumed', 'consumed_at': instance.clock.now()},
    )
    monkeypatch.setattr(instance, 'consume', AsyncMock(return_value=consumed))
    restored = AsyncMock()
    monkeypatch.setattr(instance, '_restore', restored)
    await instance.continue_turn(consumed, None)
    await instance.dispose()
    turns.run.assert_not_awaited()
    restored.assert_awaited_once_with(consumed)
