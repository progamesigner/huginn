import asyncio
import json
import re
from collections.abc import AsyncIterator, Collection
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select, text, update

from app.contracts.channels import InboundAttachment, InboundMessage
from app.contracts.notices import Notice
from app.contracts.runs import RunClaim
from app.core.channels import conversation_lock_key
from app.features.channels.services import TranscriptionService
from app.features.channels.telegram.gateways import OutboxGateway
from app.features.channels.telegram.inbox import TelegramInbox
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.runs.background import TurnWorker
from app.features.runs.inputs import TurnInputs
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.database import DatabaseManager
from lib.llm import TextSegment
from lib.redis import RedisManager
from tests.helpers.logging import make_logger

from .test_crash_recovery_pg import Bot, Model, Process, eventually, says

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
async def bot(database_url: str, redis_url: str) -> AsyncIterator[Bot]:
    bot = Bot(database_url, redis_url)
    yield bot
    # Attachments are kept without an expiry, so later tests would count them.
    database = DatabaseManager({None: database_url})
    async with database.transaction() as session:
        await session.execute(
            text(
                'DELETE FROM blob WHERE id IN (SELECT b.blob_id'
                ' FROM conversation_event_blob b'
                ' JOIN conversation_event e ON e.id = b.event_id'
                ' JOIN conversation c ON c.id = e.conversation_id'
                ' JOIN chat ON chat.id = c.chat_id WHERE chat.channel = :channel)',
            ),
            {'channel': bot.name},
        )
    await database.dispose()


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
        await process.command(99, '/cancel')
        await eventually(process.settled)


async def test_voice_waits_for_claim_with_only_its_file_reference(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await process.update(2, message=voice(process, 2))
        waiting = [
            (item, run) for item, run in await inputs(process) if item.update_id == 2
        ]
        assert len(waiting) == 1
        item, run = waiting[0]
        assert run.status == 'queued'
        assert item.event_id is None
        assert 'synthetic-voice' in json.dumps(item.message)
        await process.command(99, '/cancel')
        await eventually(process.settled)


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


async def test_failed_marker_write_preserves_both_recovery_payloads(bot: Bot) -> None:
    message = InboundMessage(
        channel=bot.name,
        chat=str(bot.chat),
        event='1',
        id='1',
        kind='telegram',
        text='waiting',
    )
    field = f'{bot.name}:1'
    key = f'telegram:{field}'
    payload = message.model_dump_json().encode()
    redis = RedisManager({None: bot.redis_url})
    inbox = TelegramInbox(redis, logger=make_logger())
    try:
        async with redis.connect() as client:
            await client.set(key, 'waiting', ex=60)
            for name in ('telegram:open', 'telegram:importing'):
                await client.hset(name, field, payload)
            with patch('app.features.channels.telegram.inbox._DEDUPE_TTL', 0):
                await inbox.settle((message,))
            assert await client.get(key) == b'waiting'
            for name in ('telegram:open', 'telegram:importing'):
                assert await client.hget(name, field) == payload
            await inbox.settle((message,))
            assert await client.get(key) == b'started'
            assert 21590 <= await client.ttl(key) <= 21600
            for name in ('telegram:open', 'telegram:importing'):
                assert not await client.hexists(name, field)
    finally:
        await redis.dispose()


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
        await process.command(99, '/cancel')
        await eventually(process.settled)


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


def voice(process: Process, number: int) -> dict[str, object]:
    message = process.said(number)
    del message['text']
    message['from'] = {'id': 42, 'is_bot': False, 'first_name': 'Sam'}
    message['voice'] = {
        'file_id': 'synthetic-voice',
        'file_unique_id': 'voice-2',
        'duration': 3,
        'mime_type': 'audio/ogg',
    }
    return message


async def test_voice_download_and_transcription_hold_the_claim(bot: Bot) -> None:
    async with bot.running(model := Model(says('done'))) as process:

        async def fetch(attachment: InboundAttachment) -> bytes:
            [(item, run)] = await inputs(process)
            assert run.status == 'running'
            assert item.event_id is None
            return b'fixture'

        async def transcribe(mime: str, data: bytes) -> str:
            assert data == b'fixture'
            [(_, run)] = await inputs(process)
            assert run.status == 'running'
            return 'synthetic transcript'

        with (
            patch.object(OutboxGateway, 'fetch', side_effect=fetch) as download,
            patch.object(
                TranscriptionService,
                'transcribe',
                side_effect=transcribe,
            ) as speech,
        ):
            await process.update(2, message=voice(process, 2))
            await eventually(process.settled)
        download.assert_awaited_once()
        speech.assert_awaited_once()
        assert 'synthetic transcript' in model.requests[0].model_dump_json()
        assert bot.sent == [('done', None)]


async def test_rejected_voice_commits_one_notice_before_worker_death(bot: Bot) -> None:
    blocked = asyncio.Event()

    async def stall(*args: object) -> None:
        blocked.set()
        await asyncio.Event().wait()

    with (
        patch.object(OutboxGateway, 'fetch', side_effect=ConnectionError),
        patch.object(TurnWorker, '_end', stall),
    ):
        async with bot.running(Model()) as first:
            await first.update(1, message=voice(first, 1))
            await asyncio.wait_for(blocked.wait(), 8)
            await bot.heard(1)
            [(_, run)] = await inputs(first)
            assert isinstance(run.output, dict)
            assert 'telegram_failure_event' in run.output
            await first.die()
    async with bot.running(idle := Model()) as second:
        await eventually(second.settled)
        [(item, run)] = await inputs(second)
        assert run.status == 'failed'
        assert item.message is None
        assert not idle.requests
        assert len(bot.sent) == 1
        assert 'voice message' in bot.sent[0][0]


async def test_an_unrelated_notice_does_not_replace_the_failure(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.receive(1, 'fixture')
        await asyncio.wait_for(model.stuck.wait(), 8)
        [(_, run)] = await inputs(process)
        await process.recovery.outbox.service().publish(
            bot.name,
            str(bot.chat),
            Notice(code='command.steered'),
            run_id=run.id,
        )
        model.free.set()
        await eventually(process.settled)
        await bot.heard(2)
        assert len(bot.sent) == 2
        assert sum('Please try again' in text for text, _ in bot.sent) == 1
        [(_, ended)] = await inputs(process)
        assert ended.status == 'failed'
        assert not ended.output


async def test_import_replays_after_commit_before_redis_cleanup(bot: Bot) -> None:
    message = InboundMessage(
        channel=bot.name,
        chat=str(bot.chat),
        event='77',
        id='77',
        kind='telegram',
        text='fixture',
    )
    field = f'{bot.name}:77'
    async with bot.running(model := Model(says('done'))) as process:
        await process.recovery.dispose()
        async with process.redis.connect() as client:
            await client.set(f'telegram:{field}', 'waiting', ex=60)
            await client.hset('telegram:open', field, message.model_dump_json())
            mailbox = f'telegram:{bot.name}:mailbox:{bot.chat}'
            await client.rpush(mailbox, message.model_dump_json())
            with patch.object(TelegramInbox, 'settle', AsyncMock()):
                await process.recovery.recover()
                await bot.heard(1)
                assert not await client.hexists('telegram:open', field)
                assert await client.hexists('telegram:importing', field)
                assert not await client.llen(mailbox)
                assert await client.get(f'telegram:{field}') == b'started'
            await process.recovery.recover()
            await eventually(process.settled)
            assert not await client.hexists('telegram:open', field)
            assert not await client.hexists('telegram:importing', field)
            assert len(await inputs(process)) == 1
            assert len(model.requests) == 1


async def test_started_legacy_message_gets_one_resend_notice(bot: Bot) -> None:
    message = InboundMessage(
        channel=bot.name,
        chat=str(bot.chat),
        event='78',
        id='78',
        kind='telegram',
        text='fixture',
    )
    field = f'{bot.name}:78'
    async with bot.running(model := Model()) as process:
        await process.recovery.dispose()
        async with process.redis.connect() as client:
            await client.set(f'telegram:{field}', 'started', ex=60)
            await client.hset('telegram:open', field, message.model_dump_json())
            await process.recovery.recover()
            await bot.heard(1)
            await eventually(process.settled)
            await process.receive(78, 'fixture')
            assert not await inputs(process)
            assert not model.requests
            assert len(bot.sent) == 1
            assert 'send it again' in bot.sent[0][0]


async def test_retry_after_old_reservation_without_payload_is_accepted(
    bot: Bot,
) -> None:
    async with bot.running(Model(says('done'))) as process:
        async with process.redis.connect() as client:
            await client.set(f'telegram:{bot.name}:5', 'waiting', ex=60)
        await process.receive(5, 'retry')
        [(item, _)] = await inputs(process)
        assert item.update_id == 5
        assert await bot.heard(1) == [('done', None)]


async def test_arrival_during_stop_commits_after_the_drop_count(bot: Bot) -> None:
    from app.features.tasks.stops import StopRepository

    entered, release = asyncio.Event(), asyncio.Event()
    waiting = StopRepository.waiting

    async def pause(self: StopRepository, runs: Collection[UUID]) -> dict[UUID, int]:
        counts = await waiting(self, runs)
        entered.set()
        await release.wait()
        return counts

    async with bot.running(model := Model()) as process:
        await process.receive(1, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await asyncio.gather(process.receive(2, 'next'), process.receive(2, 'next'))
        await process.receive(3, 'last')
        with patch.object(StopRepository, 'waiting', pause):
            stop = asyncio.create_task(process.command(4, '/cancel'))
            await asyncio.wait_for(entered.wait(), 8)
            model.rounds.append(says('after stop'))
            after = asyncio.create_task(process.receive(5, 'after'))
            await asyncio.sleep(0)
            assert not after.done()
            release.set()
            await asyncio.gather(stop, after)
        await bot.heard(2)
        await eventually(process.settled)
        assert sum('2 waiting messages' in text for text, _ in bot.sent) == 1
        rows = await inputs(process)
        assert [(item.update_id, run.status) for item, run in rows] == [
            (1, 'cancelled'),
            (2, 'cancelled'),
            (3, 'cancelled'),
            (5, 'succeeded'),
        ]
        assert bot.sent[-1] == ('after stop', None)


async def test_bound_caption_and_voice_survive_download_loss(bot: Bot) -> None:
    with (
        patch.object(OutboxGateway, 'fetch', return_value=b'fixture') as download,
        patch.object(
            TranscriptionService,
            'transcribe',
            return_value='saved speech',
        ) as speech,
    ):
        async with bot.running(model := Model()) as first:
            await first.update(1, message={**voice(first, 1), 'caption': 'caption'})
            await asyncio.wait_for(model.stuck.wait(), 8)
            [(item, _)] = await inputs(first)
            assert item.event_id is not None
            await first.die()
        download.side_effect = ConnectionError
        async with bot.running(replay := Model(says('done'))) as second:
            await eventually(second.settled)
            assert await bot.heard(1) == [('done', None)]
            prompt = replay.requests[0].model_dump_json()
            assert prompt.count('saved speech') == 1
            assert 'caption' in prompt
        download.assert_awaited_once()
        speech.assert_awaited_once()


async def test_repeated_stop_cannot_cancel_a_later_arrival(bot: Bot) -> None:
    async with bot.running(model := Model()) as process:
        await process.command(1, '/cancel')
        await bot.heard(1)
        await process.receive(2, 'next')
        await asyncio.wait_for(model.stuck.wait(), 8)
        async with process.redis.connect() as client:
            await client.delete(f'telegram:{bot.name}:1')
        await process.command(1, '/cancel')
        model.rounds.append(says('done'))
        model.free.set()
        await eventually(process.settled)
        await bot.heard(2)
        assert bot.sent[1:] == [('done', None)]


@pytest.mark.parametrize('command', ['/new', '/compact', '/unknown'])
async def test_completed_command_does_not_repeat_after_crash(
    bot: Bot,
    command: str,
) -> None:
    blocked = asyncio.Event()

    async def stall(*args: object) -> None:
        blocked.set()
        await asyncio.Event().wait()

    with patch.object(TurnWorker, '_end', stall):
        async with bot.running(Model()) as first:
            await first.command(1, command)
            await asyncio.wait_for(blocked.wait(), 8)
            await bot.heard(1)
            async with first.database.transaction() as session:
                await session.execute(
                    update(AgentRunRecord)
                    .where(
                        AgentRunRecord.created_by == f'telegram:{bot.name}',
                    )
                    .values(attempt_count=AgentRunRecord.max_attempts),
                )
            await first.die()
    async with bot.running(Model()) as second:
        await eventually(second.settled)
        assert len(bot.sent) == 1
        [(_, run)] = await inputs(second)
        assert run.status == 'succeeded'


@pytest.mark.parametrize('caption', ['', 'caption'])
async def test_unreadable_voice_in_batch_does_not_hide_the_failure(
    bot: Bot,
    caption: str,
) -> None:
    with (
        patch.object(OutboxGateway, 'fetch', return_value=b'fixture'),
        patch.object(TranscriptionService, 'transcribe', return_value='  '),
    ):
        async with bot.running(model := Model()) as process:
            await process.receive(1, 'first')
            await asyncio.wait_for(model.stuck.wait(), 8)
            await process.update(2, message={**voice(process, 2), 'caption': caption})
            await process.receive(3, 'followup')
            model.rounds.extend([says('one'), says('two')])
            model.free.set()
            await eventually(process.settled)
            assert len(model.requests) == 2
            assert 'followup' in model.requests[-1].model_dump_json()
            assert sum('voice message' in text for text, _ in await bot.heard(3)) == 1
            assert all(run.status == 'succeeded' for _, run in await inputs(process))


async def test_stop_between_command_start_and_reset_preserves_history(bot: Bot) -> None:
    start = TelegramOutbox.start_command
    async with bot.running(Model()) as process:

        async def stop(outbox: TelegramOutbox, claim: RunClaim) -> None:
            await start(outbox, claim)
            await process.command(2, '/cancel')

        with patch.object(TelegramOutbox, 'start_command', stop):
            await process.command(1, '/new')
            await eventually(process.settled)
        [(_, run)] = await inputs(process)
        assert run.status == 'cancelled'
        async with process.database.session() as session:
            assert (
                await session.scalar(
                    text(
                        'SELECT count(*) FROM conversation WHERE chat_id=:chat',
                    ),
                    {'chat': run.chat_id},
                )
                == 1
            )


async def test_import_survives_death_before_sql_commit(bot: Bot) -> None:
    message = InboundMessage(
        channel=bot.name,
        chat=str(bot.chat),
        event='89',
        id='89',
        kind='telegram',
        text='legacy',
        thread_key='8',
    )
    field = f'{bot.name}:89'
    async with bot.running(model := Model(says('done'))) as process:
        await process.recovery.dispose()
        async with process.redis.connect() as client:
            await client.set(f'telegram:{field}', 'waiting', ex=60)
            await client.hset('telegram:open', field, message.model_dump_json())
            mailbox = f'telegram:{bot.name}:mailbox:{bot.chat}:t:8'
            await client.rpush(mailbox, message.model_dump_json())
            actor = process.recovery.actor()

            async def recover() -> bool:
                return await actor.take_up(
                    bot.name,
                    str(bot.chat),
                    frozenset({'89'}),
                    AsyncMock(),
                    thread_key='8',
                )

            with (
                patch.object(TurnInputs, 'enqueue', side_effect=ConnectionError),
                pytest.raises(ConnectionError),
            ):
                await recover()
            assert not await inputs(process)
            assert not await client.llen(mailbox)
            assert not await client.hexists('telegram:open', field)
            assert await client.hexists('telegram:importing', field)
            assert await recover()
            await eventually(process.settled)
            assert len(model.requests) == 1
            assert not await client.hexists('telegram:importing', field)


async def test_bound_image_is_read_from_the_event_after_a_crash(bot: Bot) -> None:
    with patch.object(OutboxGateway, 'fetch', return_value=b'fixture') as download:
        async with bot.running(model := Model()) as first:
            picture = voice(first, 1)
            del picture['voice']
            picture['photo'] = [
                {
                    'file_id': 'synthetic-image',
                    'file_unique_id': 'image-1',
                    'width': 20,
                    'height': 20,
                },
            ]
            await first.update(1, message=picture)
            await asyncio.wait_for(model.stuck.wait(), 8)
            [(item, _)] = await inputs(first)
            assert item.event_id is not None
            await first.die()
        download.side_effect = ConnectionError
        async with bot.running(replay := Model(says('done'))) as second:
            await eventually(second.settled)
            assert await bot.heard(1) == [('done', None)]
            assert replay.requests[0].messages == model.requests[0].messages
        download.assert_awaited_once()


async def test_group_senders_survive_the_queue_and_a_worker_death(bot: Bot) -> None:
    async def say(process: Process, number: int, user: int, words: str) -> None:
        said = {
            **process.said(number, words),
            'chat': {'id': bot.chat, 'type': 'group'},
            'from': {'id': user, 'is_bot': False, 'first_name': 'Sam'},
        }
        await process.update(number, message=said)

    async with bot.running(model := Model()) as first:
        await say(first, 1, 41, 'first')
        await asyncio.wait_for(model.stuck.wait(), 8)
        await say(first, 2, 42, 'second')
        await say(first, 3, 43, 'third')
        await first.die()
    async with bot.running(replay := Model(says('one'), says('two'))) as second:
        await eventually(second.settled)
        await bot.heard(2)
    redone, batch = (
        [
            ''.join(
                part.text for part in message.segments if isinstance(part, TextSegment)
            )
            for message in request.messages
            if message.role == 'user'
        ]
        for request in replay.requests
    )
    # The batch also carries the first message, as history.
    for turn, senders in (
        (redone, ((41, 'first'),)),
        (batch[1:], ((42, 'second'), (43, 'third'))),
    ):
        for entry, (user, words) in zip(turn, senders, strict=True):
            tag, body = entry.split('\n', 1)
            assert tag.startswith('<message at="')
            assert re.search(rf' from="[^"]+:{user}"', tag)
            assert body == words
        assert ' tz="' in turn[-1]
        assert all(' tz="' not in entry for entry in turn[:-1])
