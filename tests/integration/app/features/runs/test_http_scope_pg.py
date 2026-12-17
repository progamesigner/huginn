from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.runs.entities import RunScope, RunSpec
from app.features.runs.repositories.repository import RunRepository
from lib.guid import GUIDManager
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


async def test_bound_chat_scope_is_additional_and_never_covers_other_chats(
    session: AsyncSession,
) -> None:
    mapped_tables()
    repository = RunRepository(session, GUIDManager())
    channel, chat = 'telegram-test-' + uuid4().hex, uuid4().hex
    now = datetime.now(UTC)
    bound, _ = await repository.create(
        RunSpec(
            kind='work',
            executors=('box/codex/default',),
            payload={},
            origin=(channel, chat),
        ),
        'agent:scout',
        None,
        now,
    )
    other, _ = await repository.create(
        RunSpec(
            kind='work',
            executors=('box/codex/default',),
            payload={},
            origin=(channel, 'other'),
        ),
        'agent:scout',
        None,
        now,
    )
    scope = RunScope(
        creator='http:web',
        channel='web',
        executors=None,
        bound_channel=channel,
        bound_chat=chat,
        agents=frozenset({'scout'}),
    )
    other_agent, _ = await repository.create(
        RunSpec(
            kind='work',
            executors=('box/codex/default',),
            payload={},
            origin=(channel, chat),
        ),
        'agent:admin-agent',
        None,
        now,
    )
    assert await repository.detail(scope, other_agent.id) is None
    assert await repository.cancel(scope, other_agent.id, now) is None
    assert await repository.detail(scope, bound.id) is not None
    assert await repository.detail(scope, other.id) is None
    page, cursor = await repository.page(scope, limit=1)
    assert [run.id for run in page] == [bound.id]
    assert cursor is None
