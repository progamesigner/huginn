from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import DELIVERY_LEASE
from app.core.channels import topic_key
from app.features.runs.repositories.background import TurnRepository
from lib.guid import GUIDManager
from tests.architecture.test_migrations import _cloned_db, _drive
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('keyed', [None, 0, 1])
async def test_overlapping_legacy_claims_drain_before_the_queue(
    database_url: str,
    keyed: int | None,
) -> None:
    mapped_tables()
    now = datetime(2030, 1, 1, tzinfo=UTC)
    chat, conversation = uuid4(), uuid4()
    ids = [uuid4() for _ in range(3)]
    async with _cloned_db(database_url, 'b4c5d6e7f814') as engine:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    'insert into chat(id, channel, external_id, created_at, updated_at) '
                    "values (:id, 'test', '1', now(), now())",
                ),
                {'id': chat},
            )
            await connection.execute(
                text(
                    'insert into conversation(id, chat_id, thread_key, started_at) '
                    "values (:id, :chat, '9', now())",
                ),
                {'id': conversation, 'chat': chat},
            )
            for index, run in enumerate(ids):
                await connection.execute(
                    text("""
                    insert into agent_run
                        (id, chat_id, conversation_id, agent, runtime_kind, kind,
                         workspace_key, prompt, timeout_s, created_by, created_at,
                         updated_at, not_before_at, max_attempts)
                    values (:id, :chat, :conv, 'a', 'api', 'turn', 'w', 'p', 60,
                            'trigger:test', :t, :t, :t, 3)
                    """),
                    {
                        'id': run,
                        'chat': chat,
                        'conv': conversation,
                        't': now + timedelta(seconds=index),
                    },
                )
        # Two v0.18 processes could commit claims before either took the Redis lock.
        for index in range(2):
            async with engine.begin() as connection:
                assert (
                    await connection.scalar(
                        text("""
                        update agent_run set status='running', not_before_at=:until
                        where id=(select id from agent_run where status='queued'
                            and not_before_at <= :now order by not_before_at, id
                            limit 1 for no key update skip locked)
                        returning id
                        """),
                        {
                            'now': now + timedelta(seconds=5),
                            'until': now + DELIVERY_LEASE + timedelta(seconds=index),
                        },
                    )
                    == ids[index]
                )
        await _drive(engine, 'up', 'head')
        async with AsyncSession(engine) as session:
            if keyed is not None:
                await session.execute(
                    text('update agent_run set topic_key=:key where id=:id'),
                    {'key': topic_key(chat, '9'), 'id': ids[keyed]},
                )
                await session.commit()
            turns = TurnRepository(session, GUIDManager())
            assert await turns.claim(now + DELIVERY_LEASE, topic=True) is None
            later = now + 2 * DELIVERY_LEASE
            for index in [1, 0, 2] if keyed == 1 else [0, 1, 2]:
                taken = await turns.claim(later, topic=True)
                assert taken is not None
                assert taken.claim.run == ids[index]
                assert taken.abandoned == (index != 2)
                await session.commit()
                async with AsyncSession(engine) as peer:
                    assert (
                        await TurnRepository(peer, GUIDManager()).claim(
                            later,
                            topic=True,
                        )
                        is None
                    )
                await turns.end(taken, None, later)
                await session.commit()
