import asyncio
import json

import pytest
from sqlalchemy import select

from app.contracts.channels import InboundMessage
from app.core.channels import conversation_lock_key
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.redis import RedisManager

from .test_crash_recovery_pg import Bot, Model, Process, eventually, says

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
def bot(database_url: str, redis_url: str) -> Bot:
    return Bot(database_url, redis_url)


async def inputs(process: Process) -> list[tuple[TurnInputRecord, AgentRunRecord]]:
    async with process.database.session() as session:
        rows = await session.execute(
            select(TurnInputRecord, AgentRunRecord)
            .join(AgentRunRecord, AgentRunRecord.id == TurnInputRecord.run_id)
            .where(TurnInputRecord.channel == process.bot.name)
            .order_by(TurnInputRecord.update_id),
        )
        return list(rows.tuples())


async def test_ack_commits_one_waiting_turn_even_when_updates_repeat(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.receive(2, 'second')
        await process.receive(2, 'second')
        await process.receive(3, 'third')
        rows = await inputs(process)
        assert [item.update_id for item, _ in rows] == [1, 2, 3]
        first, second, third = rows
        assert first[0].event_id is not None
        assert first[1].status == 'running'
        assert second[1].id == third[1].id != first[1].id
        for item, run in rows[1:]:
            assert run.status == 'queued'
            assert item.event_id is None
            assert item.message is not None
            assert run.topic_key == first[1].topic_key is not None


async def test_voice_waits_for_claim_with_only_its_file_reference(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        message = process.said(2)
        del message['text']
        message['from'] = {'id': 42, 'is_bot': False, 'first_name': 'Sam'}
        message['voice'] = {
            'file_id': 'synthetic-voice',
            'file_unique_id': 'voice-2',
            'duration': 3,
            'mime_type': 'audio/ogg',
        }
        await process.update(2, message=message)
        waiting = [
            (item, run) for item, run in await inputs(process) if item.update_id == 2
        ]
        assert len(waiting) == 1
        item, run = waiting[0]
        assert run.status == 'queued'
        assert item.event_id is None
        assert 'synthetic-voice' in json.dumps(item.message)


async def test_cancel_counts_waiting_messages_once_and_clears_them(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.receive(2, 'second')
        await process.receive(2, 'second')
        await process.receive(3, 'third')
        await process.command(4, '/cancel')

        async def counted() -> bool:
            return any(
                '2 waiting messages will not be answered' in text
                for text, _ in bot.sent
            )

        await eventually(counted)
        waiting = [
            (item, run)
            for item, run in await inputs(process)
            if item.update_id in (2, 3)
        ]
        assert len(waiting) == 2
        for item, run in waiting:
            assert run.status == 'cancelled'
            assert run.finished_at is not None
            assert item.message is None
            assert item.event_id is None
        assert len(model.requests) == 1


async def test_import_respects_old_lock_and_keeps_dedupe_after_settlement(
    bot: Bot,
) -> None:
    message = InboundMessage(
        channel=bot.name,
        chat=str(bot.chat),
        event='71',
        id='71',
        kind='telegram',
        text='waiting',
    )
    field = f'{bot.name}:71'
    lock = conversation_lock_key(bot.name, str(bot.chat))
    redis = RedisManager({None: bot.redis_url})
    try:
        async with redis.connect() as client:
            await client.set(lock, 'old-worker', ex=60)
            await client.set(f'telegram:{field}', 'waiting', ex=60)
            await client.hset('telegram:open', field, message.model_dump_json())
            async with bot.running(model := Model(says('done'))) as process:
                await process.recovery.recover()
                await process.recovery.recover()
                assert await client.hexists('telegram:open', field)
                assert not await inputs(process)
                await client.delete(lock)
                await process.recovery.recover()
                await bot.heard(1)
                await eventually(process.settled)
                await process.receive(71, 'waiting')
                rows = await inputs(process)
                assert len(rows) == 1
                item, run = rows[0]
                assert item.update_id == 71
                assert item.event_id is not None
                assert item.message is None
                assert run.finished_at is not None
                assert len(model.requests) == 1
                assert await client.get(f'telegram:{field}') == b'started'
    finally:
        await redis.dispose()


@pytest.mark.parametrize('command', ['/new', '/compact'])
async def test_history_commands_separate_waiting_batches(
    bot: Bot,
    command: str,
) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.receive(2, 'before')
        await process.command(3, command)
        await process.receive(4, 'after')
        rows = await inputs(process)
        assert [item.update_id for item, _ in rows] == [1, 2, 3, 4]
        assert len({run.id for _, run in rows}) == 4
        assert all(run.status == 'queued' for _, run in rows[1:])


async def test_finished_answer_survives_restart_and_duplicate_webhook(bot: Bot) -> None:
    async with bot.running(Model(says('done'))) as first:
        await first.receive(1, 'first')
        assert await bot.heard(1) == [('done', None)]
        await first.die()
    async with bot.running(idle := Model()) as second:
        await second.receive(1, 'first')

        async def finished() -> bool:
            rows = await inputs(second)
            return len(rows) == 1 and rows[0][1].finished_at is not None

        await eventually(finished)
        [(item, run)] = await inputs(second)
        assert item.event_id is not None
        assert item.message is None
        assert run.status == 'succeeded'
        assert not idle.requests
        assert bot.sent == [('done', None)]
