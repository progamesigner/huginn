from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import ExecutorSelection
from app.core.config.registry import HuginnConfig
from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.runs.cooldowns import ExecutorCooldowns
from app.features.runs.entities import ADMIN
from app.features.runs.repositories.repository import RunRepository
from app.features.runs.services import RunService
from app.features.runs.sources.sqlalchemy import AgentRunAttemptRecord, AgentRunRecord
from tests.helpers.redis import make_redis
from tests.unit.app.features.runs.test_executor_claims import StoredRedis

_NOW = datetime(2026, 12, 15, tzinfo=UTC)
_NAME = 'urd/claude/main'
_OPUS = ExecutorSelection(executor=_NAME, model='opus')
_SONNET = ExecutorSelection(executor=_NAME, model='sonnet')


def _run() -> AgentRunRecord:
    return AgentRunRecord(
        id=UUID(int=1),
        claim=1,
        kind='work',
        runtime_kind='runner',
        agent='scout',
        payload={},
        prompt='',
        priority=0,
        timeout_s=60,
        claim_timeout_s=45,
        status='queued',
        attempt_count=0,
        max_attempts=4,
        not_before_at=_NOW - timedelta(minutes=2),
        created_by='test',
        session_mode='shared',
        workspace_key='test',
        resumes=False,
        created_at=_NOW,
        updated_at=_NOW,
        notify_policy='none',
    )


def _repo() -> tuple[RunRepository, MagicMock]:
    session = MagicMock(spec=AsyncSession)
    session.flush = AsyncMock()
    guid = MagicMock()
    guid.generate.return_value = UUID(int=3)
    return RunRepository(session, guid), session


@pytest.mark.parametrize('second_position', [2, 7])
async def test_same_executor_falls_to_the_next_model_and_records_its_position(
    second_position: int,
) -> None:
    repo, session = _repo()
    run = _run()
    session.scalar = AsyncMock(side_effect=[run, run, True, False])
    session.execute = AsyncMock(
        side_effect=[
            [(run.id, 1, _NAME, 'opus'), (run.id, second_position, _NAME, 'sonnet')],
            [(run.id, 1, _NAME, 'opus'), (run.id, second_position, _NAME, 'sonnet')],
        ],
    )
    claimed = await repo.claim('urd', [_NAME], _NOW, timedelta(seconds=30), (_OPUS,))
    assert claimed is not None
    assert claimed.attempt.model == 'sonnet'
    assert session.add.call_args.args[0].executor_position == second_position


@pytest.mark.parametrize('operation', ['detail', 'holding', 'route'])
async def test_attempt_reads_use_position_when_executor_names_repeat(
    operation: str,
) -> None:
    repo, session = _repo()
    run = _run()
    attempt = AgentRunAttemptRecord(
        id=UUID(int=2),
        agent_run_id=run.id,
        number=1,
        runner='urd',
        executor=_NAME,
        status='running',
        token_hash=b'hash',
        lease_until=_NOW,
        deadline_at=_NOW,
        started_at=_NOW,
    )
    attempt.executor_position = 2
    with patch.object(
        repo,
        '_executor_choices_for',
        AsyncMock(return_value={run.id: {1: _OPUS, 2: _SONNET}}),
    ):
        if operation == 'detail':
            session.scalar = AsyncMock(return_value=run)
            session.scalars = AsyncMock(return_value=[attempt])
            detail = await repo.detail(ADMIN, run.id)
            assert detail is not None
            assert detail.attempts[0].model == 'sonnet'
        elif operation == 'holding':
            session.scalar = AsyncMock(return_value=attempt)
            session.get = AsyncMock(return_value=run)
            held = await repo.holding(attempt.id, 'token')
            assert held is not None
            assert held[0].model == 'sonnet'
        else:
            session.scalar = AsyncMock(return_value=attempt)
            route = await repo.route(attempt.id, 'token')
            assert route is not None
            assert route[0] == _SONNET


async def test_claim_does_not_select_a_pair_added_after_the_cooldown_snapshot() -> None:
    repo, session = _repo()
    run = _run()
    session.scalar = AsyncMock(side_effect=[run, run, True, False])
    session.execute = AsyncMock(
        side_effect=[
            [(run.id, 1, _NAME, 'opus'), (run.id, 2, _NAME, 'sonnet')],
            [(run.id, 1, _NAME, 'opus'), (run.id, 2, _NAME, 'sonnet')],
        ],
    )
    claimed = await repo.claim(
        'urd',
        [_NAME],
        _NOW,
        timedelta(seconds=30),
        checked=(_SONNET,),
    )
    assert claimed is not None
    assert claimed.attempt.model == 'sonnet'


async def test_empty_snapshot_cannot_claim_a_new_run_during_executor_cooldown() -> None:
    service = RunService(*(MagicMock() for _ in range(9)))
    service.config = HuginnConfig(
        {RUNNERS.key: RunnerConfigList({'urd': RunnerConfig(token=SecretStr('test'))})},
    )
    clock = MagicMock()
    clock.now.return_value = _NOW
    service.clock = clock
    service.cooldowns = ExecutorCooldowns(make_redis(StoredRedis()))
    await service.cooldowns.cool(_NAME, _NOW + timedelta(minutes=5), _NOW)
    inserted = []

    async def snapshot(*_: object) -> list[ExecutorSelection]:
        inserted.append('a concurrent transaction queued the run')
        return []

    with patch('app.features.runs.services.RunRepository') as repository:
        repository.return_value.claim_targets = AsyncMock(side_effect=snapshot)
        repository.return_value.claim = AsyncMock(
            side_effect=AssertionError(
                'must not claim the newly queued, cooled executor',
            ),
        )
        assert await service.claim('urd', [_NAME], 0) is None
        assert inserted
        repository.return_value.claim.assert_not_awaited()


async def test_pinned_resume_keeps_the_claimed_position_and_model() -> None:
    repo, session = _repo()
    run = _run()
    run.attempt_count = 1
    session.scalar = AsyncMock(side_effect=[run, run, True, False, 7])
    session.execute = AsyncMock(
        side_effect=[
            [(run.id, 1, _NAME, 'opus'), (run.id, 7, _NAME, 'sonnet')],
            [(run.id, 1, _NAME, 'opus'), (run.id, 7, _NAME, 'sonnet')],
        ],
    )
    claimed = await repo.claim('urd', [_NAME], _NOW, timedelta(seconds=30))
    assert claimed is not None
    assert claimed.attempt.model == 'sonnet'
    assert session.add.call_args.args[0].executor_position == 7


async def test_cooldown_reporting_cools_the_model_at_the_claimed_position() -> None:
    service = RunService(*(MagicMock() for _ in range(9)))
    clock = MagicMock()
    clock.now.return_value = _NOW
    service.clock = clock
    service.cooldowns = ExecutorCooldowns(make_redis(StoredRedis()))
    with patch('app.features.runs.services.RunRepository') as repository:
        repository.return_value.route = AsyncMock(
            return_value=(_SONNET, [_OPUS, _SONNET]),
        )
        wait, _ = await service._rest(
            UUID(int=2),
            'token',
            timedelta(minutes=5),
            None,
            'model',
        )
    assert wait == timedelta(0)
    assert set(await service.cooldowns.cooled((_OPUS, _SONNET), _NOW)) == {_SONNET}


def test_executor_positions_are_unique_and_attempts_persist_the_position() -> None:
    from sqlalchemy import Table, UniqueConstraint

    from app.features.runs.sources.sqlalchemy import AgentRunExecutorRecord

    table = AgentRunExecutorRecord.__table__
    assert isinstance(table, Table)
    unique = {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert ('agent_run_id', 'position') in unique
    assert ('agent_run_id', 'executor') not in unique
    assert not AgentRunAttemptRecord.__table__.c.executor_position.nullable


@pytest.mark.parametrize('attempt_count', [0, 1])
async def test_claim_releases_a_busy_binding_before_trying_the_next_candidate(
    attempt_count: int,
) -> None:
    repo, session = _repo()
    run = _run()
    run.chat_id, run.conversation_id = UUID(int=8), UUID(int=9)
    run.attempt_count = attempt_count
    session.scalar = AsyncMock(side_effect=[run, None])
    with patch(
        'app.features.runs.repositories.repository.try_lock_conversation',
        new_callable=AsyncMock,
        return_value=False,
    ) as lock:
        assert await repo.claim('urd', [_NAME], _NOW, timedelta(seconds=30)) is None
    lock.assert_awaited_once_with(session, run.chat_id, run.conversation_id)
    reservation = session.begin_nested.return_value.__aenter__.return_value
    reservation.rollback.assert_awaited_once()
    for call in session.scalar.await_args_list:
        assert call.args[0]._for_update_arg is None
    session.add.assert_not_called()


async def test_claim_locks_the_conversation_before_the_run() -> None:
    repo, session = _repo()
    run = _run()
    run.chat_id, run.conversation_id = UUID(int=8), UUID(int=9)
    trace = []
    values = iter((run, run, True, False))

    async def scalar(statement: object) -> object:
        trace.append(
            'run'
            if getattr(statement, '_for_update_arg', None) is not None
            else 'candidate',
        )
        return next(values)

    async def conversation(*args: object) -> bool:
        trace.append('conversation')
        return True

    repo._resumed = AsyncMock(return_value={})
    session.scalar = AsyncMock(side_effect=scalar)
    session.execute = AsyncMock(
        side_effect=[
            [(run.id, 1, _NAME, None)],
            [(run.id, 1, _NAME, None)],
            [(run.chat_id, 'tg', '42')],
        ],
    )
    with patch(
        'app.features.runs.repositories.repository.try_lock_conversation',
        AsyncMock(side_effect=conversation),
    ):
        assert await repo.claim('urd', [_NAME], _NOW, timedelta(seconds=30)) is not None
    assert trace[:3] == ['candidate', 'conversation', 'run']
