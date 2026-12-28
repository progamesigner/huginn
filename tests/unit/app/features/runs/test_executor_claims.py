from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from app.core.config.registry import HuginnConfig
from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.runs.cooldowns import ExecutorCooldowns
from app.features.runs.entities import RunSpec
from app.features.runs.exceptions import ForbiddenExecutorError
from app.features.runs.services import RunService
from tests.helpers.redis import FakeClient, make_redis


class StoredRedis(FakeClient):
    @override
    async def get(self, key: str) -> bytes | None:
        return next(
            (value for written, value, _, _ in reversed(self.writes) if written == key),
            None,
        )

    @override
    async def mget(self, keys: Sequence[str]) -> list[bytes | None]:
        return [await self.get(key) for key in keys]


async def test_runner_cannot_claim_another_runners_prefix() -> None:
    service = RunService(*(MagicMock() for _ in range(9)))
    service.config = HuginnConfig(
        {RUNNERS.key: RunnerConfigList({'urd': RunnerConfig(token=SecretStr('test'))})},
    )
    with pytest.raises(ForbiddenExecutorError):
        await service.claim('urd', ['urd-other/codex/main'], 0)
    with patch('app.features.runs.services.RunRepository') as repository:
        repository.return_value.claim_targets = AsyncMock(return_value=[])
        repository.return_value.claim = AsyncMock(return_value=None)
        service.cooldowns.cooled = AsyncMock(return_value={})
        assert await service.claim('urd', ['urd/codex/new-account'], 0) is None


async def test_model_cooldown_does_not_rest_other_models_or_plain_executor() -> None:
    now = datetime(2026, 12, 15, tzinfo=UTC)
    cooldowns = ExecutorCooldowns(make_redis(StoredRedis()))
    choices = RunSpec.model_validate_json(
        '{"kind":"work","payload":{},"executors":[{"executor":"urd/claude/main","model":"sonnet"},{"executor":"urd/claude/main","model":"opus"},"urd/claude/main"]}',
    ).executors
    await cooldowns.cool(
        'urd/claude/main',
        now + timedelta(minutes=1),
        now,
        model='sonnet',
    )
    cooled = await cooldowns.cooled(choices, now)
    assert choices[0] in cooled
    assert choices[1] not in cooled
    assert choices[2] not in cooled
    await cooldowns.cool('urd/claude/main', now + timedelta(minutes=2), now)
    assert len(await cooldowns.cooled(choices, now)) == 3


@pytest.mark.parametrize('model', [None, 'opus'])
async def test_executor_model_is_stored_and_returned_in_claim_payload(
    model: str | None,
) -> None:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.contracts.runs import ExecutorSelection
    from app.features.runs.repositories.repository import RunRepository
    from app.features.runs.sources.sqlalchemy import (
        AgentRunExecutorRecord,
        AgentRunRecord,
    )

    now = datetime(2026, 12, 15, tzinfo=UTC)
    executor = 'urd/claude/main'
    selection = (
        executor if model is None else ExecutorSelection(executor=executor, model=model)
    )
    record = AgentRunRecord(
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
        max_attempts=2,
        not_before_at=now,
        created_by='test',
        session_mode='shared',
        workspace_key='test',
        resumes=False,
        created_at=now,
        updated_at=now,
        notify_policy='none',
    )
    session = MagicMock(spec=AsyncSession)
    response = MagicMock()
    response.scalar_one_or_none.return_value = record
    session.execute = AsyncMock(return_value=response)
    session.flush = AsyncMock()
    guid = MagicMock()
    guid.generate.return_value = UUID(int=2)
    repository = RunRepository(session, guid)
    run, created = await repository.create(
        RunSpec(kind='work', executors=(selection,), payload={}),
        'test',
        None,
        now,
    )
    assert created
    saved = session.add.call_args.args[0]
    assert isinstance(saved, AgentRunExecutorRecord)
    assert (saved.executor, saved.model) == (executor, model)
    assert run.executors == (selection,)
    session.scalar = AsyncMock(side_effect=[record, record, True, False])
    session.execute = AsyncMock(
        side_effect=[
            [(record.id, 1, executor, model)],
            [(record.id, 1, executor, model)],
        ],
    )
    claimed = await repository.claim('urd', [executor], now, timedelta(seconds=30))
    assert claimed is not None
    payload = claimed.model_dump(mode='json')
    assert payload['attempt']['executor'] == executor
    assert payload['attempt']['model'] == model
    assert payload['run']['executors'] == (
        [executor] if model is None else [{'executor': executor, 'model': model}]
    )
    from sqlalchemy.dialects.postgresql import dialect

    query = session.scalar.call_args_list[0].args[0]
    assert 'SELECT' in str(query.compile(dialect=dialect()))


def test_executor_model_migration_upgrade_and_downgrade_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module('migrations.default.revisions.202612170000_d0e1f2a3b410')
    for fn in (
        '_backfill_events',
        '_backfill_bindings_and_sessions',
        '_backfill_outbox',
    ):
        monkeypatch.setattr(migration, fn, lambda _conn: None)
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name='postgresql',
        opts={'as_sql': True, 'output_buffer': buffer},
    )
    with Operations.context(context):
        migration.upgrade()
        migration.downgrade()
    sql = buffer.getvalue()
    assert 'UPDATE public.agent_run_attempt' in sql
    assert 'SET executor_position = choice.position' in sql
    assert 'DROP CONSTRAINT uq_agent_run_executor_agent_run_id_executor' in sql
    assert 'UNIQUE (agent_run_id, executor)' in sql
    assert 'DELETE FROM public.agent_run_executor' not in sql
    assert 'Downgrade would discard executor choices' in sql
    for table in ('agent_run_executor', 'trigger_schedule'):
        assert f'ALTER TABLE public.{table} ADD COLUMN model TEXT;' in sql
        assert f'ALTER TABLE public.{table} DROP COLUMN model;' in sql


async def test_unset_model_has_its_own_model_cooldown() -> None:
    from app.contracts.runs import ExecutorSelection

    now = datetime(2026, 12, 15, tzinfo=UTC)
    cooldowns = ExecutorCooldowns(make_redis(StoredRedis()))
    plain = 'urd/codex/main'
    modeled = ExecutorSelection(executor=plain, model='small')
    await cooldowns.cool(plain, now + timedelta(minutes=1), now, model='')
    cooled = await cooldowns.cooled((plain, modeled), now)
    assert plain in cooled
    assert modeled not in cooled
