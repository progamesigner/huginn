import asyncio

import pytest
from sqlalchemy import event, select, text

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.runs import RUN_CHANNEL
from app.features.runs.inputs import TurnInputs
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.temporal import ClockManager

from .test_crash_recovery_pg import Bot

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


def message(bot: Bot) -> InboundMessage:
    return InboundMessage(
        channel=bot.name,
        chat='17',
        thread_key='42',
        event='1',
        id='1',
        kind='telegram',
        text='synthetic',
    )


async def test_admission_statements_and_wake(database_url: str, redis_url: str) -> None:
    database = DatabaseManager({None: database_url})
    queue = TurnInputs(database, GUIDManager(), ClockManager())
    first = message(Bot(database_url, redis_url))
    second = first.model_copy(update={'event': '2', 'id': '2'})
    try:
        async with database.listen(RUN_CHANNEL) as listener:
            statements = []
            engine = database.engines[None].sync_engine
            event.listen(
                engine,
                'before_cursor_execute',
                lambda *args: statements.append(1),
            )
            counts = []
            command = first.model_copy(
                update={'event': '3', 'command': InboundCommand(name='new')},
            )
            for item, wake in (
                (first, True),
                (second, True),
                (second, False),
                (command, True),
            ):
                statements.clear()
                await queue.enqueue(item, 'fixture')
                counts.append(len(statements))
                signals = await listener.wait(1 if wake else 0.05)
                assert signals == (['queued'] if wake else [])
            assert counts == [1, 8, 4, 7]
    finally:
        await database.dispose()


async def test_concurrent_first_updates_share_one_batch(
    database_url: str,
    redis_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    queue = TurnInputs(database, GUIDManager(), ClockManager())
    first = message(Bot(database_url, redis_url))
    try:
        await asyncio.gather(
            *(
                queue.enqueue(
                    first.model_copy(update={'event': str(i), 'id': str(i)}),
                    'fixture',
                )
                for i in range(1, 7)
                for _ in range(2)
            ),
        )
        async with database.session() as session:
            rows = (
                await session.execute(
                    select(TurnInputRecord, AgentRunRecord)
                    .join(AgentRunRecord, AgentRunRecord.id == TurnInputRecord.run_id)
                    .where(TurnInputRecord.channel == first.channel),
                )
            ).all()
            assert sorted(item.update_id for item, _ in rows) == list(range(1, 7))
            assert len({run.id for _, run in rows}) == 1
            run = rows[0][1]
            assert run.topic_key == f'{run.chat_id}:42'
            assert run.workspace_key == f'conv:{run.conversation_id}'
            assert run.status == 'queued'
            assert run.payload == {'batch': True}
            assert isinstance(run.origin_scope, dict)
            assert all(isinstance(item.message, dict) for item, _ in rows)
    finally:
        await database.dispose()


async def test_aborted_admission_leaves_no_chat_or_wake(
    database_url: str,
    redis_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    queue = TurnInputs(database, GUIDManager(), ClockManager())
    first = message(Bot(database_url, redis_url))

    def abort(*args: object) -> None:
        raise ConnectionError

    try:
        async with database.listen(RUN_CHANNEL) as listener:
            engine = database.engines[None].sync_engine
            event.listen(engine, 'after_cursor_execute', abort, once=True)
            with pytest.raises(ConnectionError):
                await queue.enqueue(first, 'fixture')
            async with database.session() as session:
                assert (
                    await session.scalar(
                        text('SELECT id FROM chat WHERE channel = :channel'),
                        {'channel': first.channel},
                    )
                    is None
                )
            assert await listener.wait(0.05) == []
            await queue.enqueue(first, 'fixture')
            assert await listener.wait(1) == ['queued']
    finally:
        await database.dispose()
