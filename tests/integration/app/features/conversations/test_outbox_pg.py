import asyncio
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.features.conversations.delivery import Delivery, DeliveryError, DeliveryPlan
from app.features.conversations.events import Event, EventDraft
from app.features.conversations.repositories import delivery
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from lib.guid import GUIDManager
from tests.integration.app.features.conversations.test_event_store_pg import (
    _chat,
    _events,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _delivery_channels(session: AsyncSession) -> None:
    session.info['outbox_delivery'] = lambda channel: channel == 'event-test'


def outbox(session: AsyncSession) -> DeliveryRepository:
    return DeliveryRepository(session, GUIDManager())


async def queued(
    session: AsyncSession,
    *,
    count: int = 1,
) -> tuple[UUID, Event, tuple[DeliveryPlan, ...], tuple[Delivery, ...]]:
    chat = await _chat(session)
    events = _events(session)
    conversation = await events.open_conversation(chat)
    event = (await events.append(conversation.id, [EventDraft(author='system')]))[0]
    plans = tuple(
        DeliveryPlan(operation='message', payload={'text': str(n)})
        for n in range(count)
    )
    rows = await outbox(session).enqueue(event.id, plans)
    return chat, event, plans, rows


async def test_enqueue_is_atomic_idempotent_and_checks_changed_plan(
    session: AsyncSession,
) -> None:
    _, event, plans, rows = await queued(session, count=2)
    assert [r.part for r in rows] == [0, 1]
    assert [r.id for r in await outbox(session).enqueue(event.id, plans)] == [
        r.id for r in rows
    ]
    with pytest.raises(ValueError, match='different delivery'):
        await outbox(session).enqueue(event.id, (DeliveryPlan(operation='delete'),))
    async with session.begin_nested() as savepoint:
        new = (
            await _events(session).append(
                event.conversation_id,
                [EventDraft(author='system')],
            )
        )[0]
        await outbox(session).enqueue(new.id, plans)
        await savepoint.rollback()
    assert (
        await session.scalar(
            select(EventMessageRecord.id).where(EventMessageRecord.event_id == new.id),
        )
        is None
    )


async def test_head_of_line_backoff_failure_and_separate_chats(
    session: AsyncSession,
) -> None:
    _, event, _, rows = await queued(session, count=3)
    _, _, _, other = await queued(session)
    repository = outbox(session)
    first = await repository.claim('event-test')
    assert first
    assert first.id == rows[0].id
    await repository.fail(
        first,
        DeliveryError('rate_limit', retryable=True, retry_after=300),
        jitter=0,
    )
    second = await repository.claim('event-test')
    assert second
    assert second.id == other[0].id
    assert await repository.claim('event-test') is None
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.id == rows[0].id)
        .values(next_attempt_at=None),
    )
    first = await repository.claim('event-test')
    assert first
    await repository.fail(first, DeliveryError('forbidden'), jitter=0)
    all_rows = await repository.for_event(event.id)
    assert [r.status for r in all_rows] == ['failed'] * 3


async def test_an_unreached_message_is_retried_until_the_twentieth_attempt(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    for attempts, status in ((8, 'pending'), (18, 'pending'), (19, 'failed')):
        await session.execute(
            update(EventMessageRecord)
            .where(EventMessageRecord.event_id == event.id)
            .values(attempts=attempts, next_attempt_at=None),
        )
        claimed = await repository.claim('event-test')
        assert claimed
        error = DeliveryError('ConnectError', retryable=True)
        await repository.fail(claimed, error, jitter=0)
        assert (await repository.for_event(event.id))[0].status == status


async def test_a_permanent_failure_logs_the_event_and_the_code_only(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = MagicMock()
    monkeypatch.setattr(delivery, 'logger', logger)
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    claimed = await repository.claim('event-test')
    assert claimed
    await repository.fail(claimed, DeliveryError('HTTP_403'), jitter=0)
    logger.warning.assert_called_once_with(
        'Delivery failed for good',
        event_id=str(event.id),
        error='HTTP_403',
    )


async def test_an_expired_message_lease_is_not_resent_and_a_late_receipt_still_maps(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    first = await repository.claim('event-test')
    assert first
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.id == first.id)
        .values(next_attempt_at=text("clock_timestamp() - interval '1 second'")),
    )
    assert await repository.claim('event-test') is None
    uncertain = (await repository.for_event(event.id))[0]
    assert uncertain.status == 'failed'
    assert uncertain.ambiguous_replays == 1
    assert not await repository.complete(first, 'original')
    original = await repository.lookup(
        first.channel,
        first.external_chat_id,
        'original',
    )
    assert original
    assert original.event_id == event.id
    assert original.part == 0
    assert original.status == 'sent'
    assert original.claim_token is None
    assert original.next_attempt_at is None
    assert original.sent_at is not None
    assert len(await repository.for_event(event.id)) == 1


async def test_an_ambiguous_outcome_is_not_resent_and_unsent_release_does_not_count(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    first = await repository.claim('event-test')
    assert first
    assert await repository.release(first)
    first = await repository.claim('event-test')
    assert first
    assert first.ambiguous_replays == 0
    await repository.fail(first, DeliveryError('timeout', ambiguous=True), jitter=0)
    row = (await repository.for_event(event.id))[0]
    assert row.status == 'failed'
    assert row.ambiguous_replays == 1
    assert await repository.claim('event-test') is None


async def test_received_map_and_mutation_do_not_reuse_external_id(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    incoming = (
        await _events(session).append(
            event.conversation_id,
            [EventDraft(author='user', actor_external_id='tester')],
        )
    )[0]
    received = await repository.received(incoming.id, 'inbound')
    assert received.direction == 'in'
    assert received.status == 'received'
    inbound = await repository.lookup(
        received.channel,
        received.external_chat_id,
        'inbound',
    )
    assert inbound
    assert inbound.event_id == incoming.id
    mutation = (
        await _events(session).append(
            event.conversation_id,
            [EventDraft(author='system', kind='retraction', target_id=event.id)],
        )
    )[0]
    assert (await repository.for_event(mutation.id))[0].plan.operation == 'delete'
    first = await repository.claim('event-test')
    assert first
    await repository.complete(first, 'outbound')
    second = await repository.claim('event-test')
    assert second
    await repository.complete(second, None)
    outbound = await repository.lookup(
        received.channel,
        received.external_chat_id,
        'outbound',
    )
    assert outbound
    assert outbound.event_id == event.id


@pytest.mark.usefixtures('_migrated')
async def test_two_workers_skip_locked_chat_head_and_do_not_lock_writers(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    chats = []
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat, _, _, rows = await queued(session, count=2)
            chats.append(chat)
            chat, _, _, others = await queued(session)
            chats.append(chat)
        async with (
            AsyncSession(engine) as first,
            first.begin(),
            AsyncSession(engine) as second,
            second.begin(),
        ):
            one = await outbox(first).claim('event-test')
            two = await asyncio.wait_for(outbox(second).claim('event-test'), 3)
            assert one
            assert two
            assert {one.id, two.id} == {rows[0].id, others[0].id}
            async with AsyncSession(engine) as writer, writer.begin():
                await writer.execute(text("SET LOCAL lock_timeout = '1s'"))
                await writer.execute(
                    select(ConversationRecord)
                    .where(ConversationRecord.id.in_(chats))
                    .with_for_update(key_share=True),
                )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                delete(ConversationRecord).where(ConversationRecord.id.in_(chats)),
            )
        await engine.dispose()


async def test_pending_card_expiration_and_atomic_plan_mismatch(
    session: AsyncSession,
) -> None:
    _, event, plans, _ = await queued(session)
    repository = outbox(session)
    with pytest.raises(ValueError, match='different delivery'):
        await repository.enqueue(event.id, (*plans, DeliveryPlan(operation='delete')))
    assert len(await repository.for_event(event.id)) == 1
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.event_id == event.id)
        .values(
            delivery={
                'operation': 'message',
                'payload': {
                    'text': 'expired',
                    'expires_at': '2000-01-01T00:00:00+00:00',
                },
            },
        ),
    )
    assert await repository.claim('event-test') is None
    assert (await repository.for_event(event.id))[0].status == 'failed'


@pytest.mark.usefixtures('_migrated')
async def test_worker_crash_after_a_real_fake_send_is_never_resent(
    database_url: str,
) -> None:
    from app.features.conversations.delivery_worker import DeliveryWorker
    from lib.database import DatabaseManager

    database = DatabaseManager({None: database_url})
    chat = None
    try:
        async with database.transaction() as session:
            chat, event, _, _ = await queued(session)
        async with database.transaction() as audit:
            await audit.execute(
                text(
                    'CREATE TEMP TABLE telegram_send_audit (event_id uuid, external_message_id text) ON COMMIT DROP',
                ),
            )

            async def send(delivery: Delivery) -> str:
                assert (
                    await audit.scalar(
                        text('SELECT id FROM conversation_event WHERE id = :id'),
                        {'id': delivery.event_id},
                    )
                    == event.id
                )
                count = await audit.scalar(
                    text('SELECT count(*) FROM telegram_send_audit'),
                )
                external = str(count)
                await audit.execute(
                    text('INSERT INTO telegram_send_audit VALUES (:id,:external)'),
                    {'id': delivery.event_id, 'external': external},
                )
                if count == 0:
                    raise asyncio.CancelledError()
                return external

            worker = DeliveryWorker(database, GUIDManager(), 'event-test', send)
            with pytest.raises(asyncio.CancelledError):
                await worker.deliver_once()
            async with database.transaction() as session:
                await session.execute(
                    update(EventMessageRecord)
                    .where(EventMessageRecord.event_id == event.id)
                    .values(
                        next_attempt_at=text("clock_timestamp() - interval '1 second'"),
                    ),
                )
            assert not await worker.deliver_once()
            assert (
                await audit.scalar(text('SELECT count(*) FROM telegram_send_audit'))
                == 1
            )
            assert (
                await audit.scalar(
                    text(
                        'SELECT count(*) FROM telegram_send_audit a LEFT JOIN conversation_event e ON e.id = a.event_id WHERE e.id IS NULL',
                    ),
                )
                == 0
            )
            async with database.session() as session:
                row = (await outbox(session).for_event(event.id))[0]
                assert row.status == 'failed'
                assert row.ambiguous_replays == 1
    finally:
        async with database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(ConversationRecord.id == chat),
            )
        await database.dispose()


async def test_non_replay_excludes_boundaries_routing_latest_agent_and_previews(
    session: AsyncSession,
) -> None:
    from app.contracts.auth import ApiClient, ApiMessageTarget
    from app.core.config.registry import HuginnConfig
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.repositories.repository import (
        ConversationRepository,
    )
    from app.features.messages.conversation_http import ConversationHTTP
    from lib.temporal import ClockManager

    chat = await _chat(session)
    events = _events(session)
    conversation = await events.open_conversation(chat)
    visible, _hidden, _answer = await events.append(
        conversation.id,
        [
            EventDraft(
                author='user',
                actor_external_id='tester',
                body={'text': 'question'},
            ),
            EventDraft(
                author='user',
                actor_external_id='tester',
                body={'text': '/status', 'non_replay': True},
            ),
            EventDraft(
                author='agent',
                agent='hidden-agent',
                body={'text': 'status', 'non_replay': True},
            ),
        ],
    )
    repository = ConversationRepository(session, GUIDManager(), ClockManager())
    current = await repository.for_segment(conversation.id)
    assert current
    assert [e.id for e in await repository.read_events(current)] == [visible.id]
    assert await repository.latest_agent(current) is None
    samples = [
        item
        async for item in repository.routing_samples(
            'event-test',
            visible.occurred_at,
            8,
        )
    ]
    assert len(samples) == 1
    assert samples[0][0].id == visible.id
    external = await session.scalar(
        select(ConversationRecord.chat_id).where(ConversationRecord.id == chat),
    )
    assert external
    guid, clock = GUIDManager(), ClockManager()
    reader = ConversationHTTP(
        session,
        guid,
        clock,
        HuginnConfig(sections={}),
        ApiClient(
            key='outbox-reader',
            agents=frozenset({'hidden-agent'}),
            messages=ApiMessageTarget(channel='event-test', chat=external),
        ),
        InteractionAnchorService(guid, clock),
    )
    history = await reader.events(conversation.id, 100)
    assert [event.id for event in history.data] == [visible.id, _hidden.id, _answer.id]
    assert history.data[1].content == {'sensitive': True}
    assert history.data[2].content == {'text': 'status'}
    listing = await reader.listing(None, None, 100, None)
    assert [item.preview for item in listing.data] == ['question']


async def test_late_success_promotes_primary_and_preserves_remaining_parts(
    session: AsyncSession,
) -> None:
    _, event, plans, _ = await queued(session, count=3)
    repository = outbox(session)
    first = await repository.claim('event-test')
    assert first
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.id == first.id)
        .values(next_attempt_at=text("clock_timestamp() - interval '1 second'")),
    )
    assert await repository.claim('event-test') is None
    assert not await repository.complete(first, 'actually-sent')
    rows = await repository.for_event(event.id)
    assert [row.status for row in rows] == ['sent', 'pending', 'pending']
    assert rows[0].external_message_id == 'actually-sent'
    assert rows[0].claim_token is None
    assert rows[0].next_attempt_at is None
    assert rows[0].sent_at is not None
    assert await repository.enqueue(event.id, plans) == rows
    next_part = await repository.claim('event-test')
    assert next_part
    assert next_part.part == 1


async def test_error_codes_and_poison_payload_do_not_block_other_chats(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    _, other, _, _ = await queued(session)
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.event_id == event.id)
        .values(delivery={'operation': 'invalid'}),
    )
    repository = outbox(session)
    delivery = await repository.claim('event-test')
    assert delivery
    assert delivery.event_id == other.id
    assert (
        await session.scalar(
            select(EventMessageRecord.last_error).where(
                EventMessageRecord.event_id == event.id,
            ),
        )
        == 'InvalidPayload'
    )
    await repository.fail(
        delivery,
        DeliveryError('RateLimited', retryable=True),
        jitter=0,
    )
    assert (
        await session.scalar(
            select(EventMessageRecord.last_error).where(
                EventMessageRecord.event_id == other.id,
            ),
        )
        == 'RateLimited'
    )


@pytest.mark.parametrize('change', ['longer', 'shorter', 'payload', 'operation'])
async def test_enqueue_replay_compares_entire_original_batch(
    session: AsyncSession,
    change: str,
) -> None:
    _, event, plans, _ = await queued(session, count=2)
    changed = {
        'longer': (*plans, DeliveryPlan(operation='delete')),
        'shorter': plans[:1],
        'payload': (
            DeliveryPlan(operation='message', payload={'text': 'changed'}),
            plans[1],
        ),
        'operation': (DeliveryPlan(operation='delete'), plans[1]),
    }[change]
    with pytest.raises(ValueError, match='different delivery'):
        await outbox(session).enqueue(event.id, changed)
    assert tuple(row.plan for row in await outbox(session).for_event(event.id)) == plans


@pytest.mark.usefixtures('_migrated')
async def test_late_older_conversation_event_cannot_bypass_inflight_chat_claim(
    database_url: str,
) -> None:
    from app.features.conversations.sources.sqlalchemy import (
        EventConversationRecord,
        EventRecord,
    )

    engine = create_async_engine(database_url)
    guid = GUIDManager()
    chat = None
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat, original, _, _ = await queued(session)
            previous = await outbox(session).claim('event-test')
            assert previous
            await outbox(session).complete(previous, 'original')
            await _events(session).end_conversation(original.conversation_id)
            opened = await _events(session).open_conversation(chat)
            current = (
                await _events(session).append(opened.id, [EventDraft(author='system')])
            )[0]
            await outbox(session).enqueue(
                current.id,
                (
                    DeliveryPlan(
                        operation='message',
                        payload={'text': 'new conversation'},
                    ),
                ),
            )
        async with AsyncSession(engine) as sending, sending.begin():
            active = await outbox(sending).claim('event-test')
            assert active
            assert active.event_id == current.id
            async with AsyncSession(engine) as writer, writer.begin():
                late = guid.generate()
                writer.add(
                    EventRecord(
                        id=late,
                        conversation_id=original.conversation_id,
                        seq=2,
                        kind='revision',
                        author='system',
                        target_id=original.id,
                        body={'text': 'late edit'},
                    ),
                )
                await writer.flush()
                await writer.execute(
                    update(EventConversationRecord)
                    .where(EventConversationRecord.id == original.conversation_id)
                    .values(last_seq=2),
                )
                await outbox(writer).enqueue(
                    late,
                    (DeliveryPlan(operation='edit', payload={'text': 'late edit'}),),
                )
            async with AsyncSession(engine) as contender, contender.begin():
                assert (
                    await asyncio.wait_for(outbox(contender).claim('event-test'), 3)
                    is None
                )
        async with AsyncSession(engine) as contender, contender.begin():
            assert await outbox(contender).claim('event-test') is None
        async with AsyncSession(engine) as sending, sending.begin():
            assert await outbox(sending).complete(active, 'current')
        async with AsyncSession(engine) as contender, contender.begin():
            delivery = await outbox(contender).claim('event-test')
            assert delivery
            assert delivery.event_id == late
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                delete(ConversationRecord).where(ConversationRecord.id == chat),
            )
        await engine.dispose()


async def test_receipt_queue_follows_chat_order_across_conversations(
    session: AsyncSession,
) -> None:
    chat, first, _, parts = await queued(session, count=2)
    events = _events(session)
    second = (
        await events.append(first.conversation_id, [EventDraft(author='system')])
    )[0]
    target = await outbox(session).enqueue(
        second.id,
        (DeliveryPlan(operation='message'),),
    )
    await events.end_conversation(first.conversation_id)
    later_conversation = await events.open_conversation(chat)
    later = (await events.append(later_conversation.id, [EventDraft(author='system')]))[
        0
    ]
    later_parts = await outbox(session).enqueue(
        later.id,
        (DeliveryPlan(operation='message'),),
    )
    await queued(session)
    repository = outbox(session)
    assert [row.id for row in await repository.receipt_queue(second.id)] == [
        *(row.id for row in parts),
        target[0].id,
    ]
    assert [row.id for row in await repository.receipt_queue(later.id)] == [
        *(row.id for row in parts),
        target[0].id,
        later_parts[0].id,
    ]
    claim = await repository.claim('event-test')
    assert claim is not None
    assert claim.id == parts[0].id
    await repository.fail(
        claim,
        DeliveryError('rate_limit', retryable=True, retry_after=40),
        jitter=0,
    )
    queue = await repository.receipt_queue(second.id)
    assert queue[0].next_attempt_at is not None
    assert queue[0].attempts == 1
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.id == parts[1].id)
        .values(status='sent'),
    )
    assert [row.id for row in await repository.receipt_queue(second.id)] == [
        parts[0].id,
        target[0].id,
    ]


async def test_expiring_sent_claim_marks_the_message_uncertain(
    session: AsyncSession,
) -> None:
    await queued(session)
    repository = outbox(session)
    original = await repository.claim('event-test')
    assert original is not None
    assert await repository.expire_claim(original)
    released = (await repository.for_event(original.event_id))[0]
    assert released.status == 'sending'
    assert released.attempts == 1
    assert released.claim_token == original.claim_token
    assert await repository.claim('event-test') is None
    uncertain = (await repository.for_event(original.event_id))[0]
    assert uncertain.status == 'failed'
    assert uncertain.ambiguous_replays == 1
    assert not await repository.expire_claim(original)
    assert not await repository.complete(original, '77')
    assert (await repository.for_event(original.event_id))[0].status == 'sent'


async def test_structured_notice_renders_once_at_enqueue_and_rolls_back_atomically(
    session: AsyncSession,
) -> None:
    from app.contracts.notices import Notice
    from app.features.conversations.sources.sqlalchemy import EventRecord
    from app.features.notices.events import notice_body

    chat = await _chat(session)
    conversation = await _events(session).open_conversation(chat)
    session.info['localization_defaults'] = lambda: ('zh-TW', 'Asia/Taipei')
    event = (
        await _events(session).append(
            conversation.id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    body=notice_body(Notice(code='runner_handover')),
                ),
            ],
        )
    )[0]
    (row,) = await outbox(session).for_event(event.id)
    assert str(row.plan.payload['text']).startswith('[系統]')
    assert row.plan.payload['disable_notification'] is True
    assert event.author == 'system'
    assert isinstance(event.body, dict)
    assert 'text' not in event.body
    session.info['localization_defaults'] = lambda: ('ko', 'UTC')
    (same,) = await outbox(session).for_event(event.id)
    assert same.plan == row.plan
    async with session.begin_nested() as savepoint:
        failed = (
            await _events(session).append(
                conversation.id,
                [
                    EventDraft(
                        kind='notice',
                        author='system',
                        body=notice_body(Notice(code='turn_timeout')),
                    ),
                ],
            )
        )[0]
        assert await outbox(session).for_event(failed.id)
        await savepoint.rollback()
    assert await session.get(EventRecord, failed.id) is None
    assert not await outbox(session).for_event(failed.id)


@pytest.mark.parametrize(
    ('chat_key', 'account_locale', 'explicit', 'language', 'prefix'),
    [
        ('9001', 'zh-TW', False, None, '[系統]'),
        ('9001', None, False, None, '[システム]'),
        ('-9001', 'zh-TW', False, None, '[시스템]'),
        ('-9001', 'zh-TW', True, None, '[系統]'),
        ('-9001', None, True, None, '[システム]'),
        ('-9001', None, False, 'ja', '[システム]'),
    ],
)
async def test_notice_recipient_priority_private_fallback_and_shared_chat_defaults(
    session: AsyncSession,
    chat_key: str,
    account_locale: str | None,
    explicit: bool,
    language: str | None,
    prefix: str,
) -> None:
    from uuid import uuid4

    from app.contracts.notices import Notice
    from app.features.identities.entities import IdentitySettingsPatch
    from app.features.identities.repositories import IdentityRepository
    from app.features.notices.events import notice_body
    from lib.temporal import ClockManager

    chat_id = await _chat(session)
    chat = await session.get(ConversationRecord, chat_id)
    assert chat is not None
    chat.chat_id = chat_key
    await session.flush()
    identities = IdentityRepository(session, GUIDManager(), ClockManager())
    user = await identities.create_user(uuid4().hex, 'Person')
    await identities.link(
        user.id,
        'telegram',
        'event-test',
        '9001',
        {'language_code': 'ja'},
    )
    await identities.update_settings(
        'telegram',
        'event-test',
        '9001',
        IdentitySettingsPatch.model_validate(
            {'locale': account_locale, 'time_zone': 'Asia/Taipei'},
        ),
    )
    session.info['localization_defaults'] = lambda: ('ko', 'UTC')
    conversation = await _events(session).open_conversation(chat_id)
    event = (
        await _events(session).append(
            conversation.id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    body={
                        **notice_body(
                            Notice(
                                code='runner_unavailable_until',
                                params={'retry_at': '2026-12-17T00:00:00Z'},
                            ),
                        ),
                        'delivery': {
                            'recipient': {
                                'account': str(user.id) if explicit else None,
                                'language_code': language,
                            },
                        },
                    },
                ),
            ],
        )
    )[0]
    (row,) = await outbox(session).for_event(event.id)
    assert str(row.plan.payload['text']).startswith(prefix)
    if prefix == '[系統]':
        assert '08:00 CST' in str(row.plan.payload['text'])


async def test_anonymous_run_notices_keep_the_original_language_in_a_shared_chat(
    session: AsyncSession,
) -> None:
    from app.contracts.notices import Notice
    from app.contracts.runs import RunOrigin
    from app.features.notices.events import notice_body
    from app.features.runs.locals import LocalRuns
    from lib.temporal import ClockManager
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    chat_id = await _chat(session)
    chat = await session.get(ConversationRecord, chat_id)
    assert chat is not None
    chat.chat_id = '-9002'
    await session.flush()
    conversation = await _events(session).open_conversation(chat_id)
    run = await LocalRuns(database_for(session), GUIDManager(), ClockManager()).start(
        RunOrigin(
            agent='scout',
            actor='anonymous',
            channel='event-test',
            chat='-9002',
            conversation_id=conversation.id,
            language_code='ja',
        ),
        'work',
        source='chat',
        timeout_s=60,
        session=session,
    )
    event = (
        await _events(session).append(
            conversation.id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    agent_run_id=run.run,
                    body=notice_body(
                        Notice(code='run_still_running', params={'executor': 'local'}),
                    ),
                ),
            ],
        )
    )[0]
    (row,) = await outbox(session).for_event(event.id)
    assert str(row.plan.payload['text']).startswith('[システム]')


async def test_transcript_owns_one_notice_even_after_conversation_reset(
    session: AsyncSession,
) -> None:
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.contracts.notices import Notice
    from app.features.agents.entities import (
        RoutingPolicy,
        TranscriptExecution,
        TurnPrompt,
        TurnRequest,
    )
    from app.features.conversations.sources.sqlalchemy import EventRecord
    from app.features.messages.event_reply import RunStreamReply
    from tests.integration.app.features.conversations.test_transcript_store_pg import (
        _store,
    )
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    chat = await _chat(session)
    conversation = await _events(session).open_conversation(chat)
    (source,) = await _events(session).append(
        conversation.id,
        [EventDraft(author='user', actor_external_id='anonymous')],
    )
    await _events(session).end_conversation(conversation.id)
    await _events(session).open_conversation(chat)
    request = TurnRequest(
        channel='event-test',
        chat='unused',
        policy=RoutingPolicy(),
        prompts=(TurnPrompt(text='question', actor='anonymous', language_code='ja'),),
        execution=TranscriptExecution(
            conversation_id=conversation.id,
            first_seq=source.seq,
        ),
    )
    notice = Notice(code='runner_handover')
    await _store(database_for(session)).notice(request, notice)
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    await RunStreamReply(stream, uuid4(), 'event-test').on_notice(notice)
    frame = stream.append.call_args.args[2][0]
    assert frame.event == 'notice'
    assert frame.data == {'code': 'runner_handover', 'params': {}}
    notes = list(
        await session.scalars(
            select(EventRecord).where(
                EventRecord.kind == 'notice',
                EventRecord.conversation_id == conversation.id,
            ),
        ),
    )
    assert len(notes) == 1
    assert notes[0].target_id == source.id
    assert notes[0].author == 'system'
    assert isinstance(notes[0].body, dict)
    assert notes[0].body['code'] == 'runner_handover'
    (delivery,) = await outbox(session).for_event(notes[0].id)
    assert str(delivery.plan.payload['text']).startswith('[システム]')


def _labels(plan: DeliveryPlan) -> list[str]:
    markup = plan.payload['reply_markup']
    assert isinstance(markup, dict)
    rows = markup['inline_keyboard']
    assert isinstance(rows, list)
    return [
        str(button['text'])
        for row in rows
        if isinstance(row, list)
        for button in row
        if isinstance(button, dict)
    ]


async def test_proposal_resolution_keeps_localized_labels_and_the_original_card_body(
    session: AsyncSession,
) -> None:
    from copy import deepcopy
    from datetime import timedelta
    from uuid import uuid4

    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.sources.sqlalchemy import EventRecord
    from app.features.identities.entities import IdentitySettingsPatch
    from app.features.identities.repositories import IdentityRepository
    from app.features.interactions.entities import ActionProposal, InteractionResponse
    from app.features.interactions.repositories import InteractionRepository
    from lib.temporal import ClockManager

    clock, guid = ClockManager(), GUIDManager()
    identities = IdentityRepository(session, guid, clock)
    user = await identities.create_user(uuid4().hex, 'Person')
    await identities.link(user.id, 'telegram', 'event-test', '9003')
    await identities.update_settings(
        'telegram',
        'event-test',
        '9003',
        IdentitySettingsPatch(locale='zh-TW'),
    )
    interactions = InteractionRepository(
        session,
        guid,
        InteractionAnchorService(guid, clock),
    )
    card, _ = await interactions.create(
        'event-test',
        '9003',
        ActionProposal(
            account=user.id,
            prompt='Approve?',
            payload={'kind': 'publish'},
        ),
        clock.now(),
        clock.now() + timedelta(minutes=5),
    )
    root = await session.scalar(
        select(EventRecord).where(
            EventRecord.interaction_id == card.id,
            EventRecord.kind == 'card',
        ),
    )
    assert root is not None
    original = deepcopy(root.body)
    (message,) = await outbox(session).for_event(root.id)
    assert _labels(message.plan) == ['核准', '拒絕']
    await interactions.resolve(
        card.id,
        user.id,
        InteractionResponse(index=0, value='approve', via='button'),
        clock.now(),
    )
    revision = await session.scalar(
        select(EventRecord).where(
            EventRecord.target_id == root.id,
            EventRecord.kind == 'revision',
        ),
    )
    assert revision is not None
    (changed,) = await outbox(session).for_event(revision.id)
    assert _labels(changed.plan) == ['✓ 核准']
    assert root.body == original
    assert isinstance(revision.body, dict)
    assert 'owner' not in revision.body


async def test_explicit_recipient_never_uses_another_private_chat_owners_language(
    session: AsyncSession,
) -> None:
    from uuid import uuid4

    from app.contracts.notices import Notice
    from app.features.identities.repositories import IdentityRepository
    from app.features.notices.events import notice_body
    from lib.temporal import ClockManager

    identities = IdentityRepository(session, GUIDManager(), ClockManager())
    recipient = await identities.create_user(uuid4().hex, 'Recipient')
    other = await identities.create_user(uuid4().hex, 'Chat owner')
    await identities.link(
        recipient.id,
        'telegram',
        'event-test',
        '9201',
        {'language_code': 'ja'},
    )
    await identities.link(
        other.id,
        'telegram',
        'event-test',
        '9202',
        {'language_code': 'ko'},
    )
    chat_id = await _chat(session)
    chat = await session.get(ConversationRecord, chat_id)
    assert chat is not None
    chat.chat_id = '9202'
    await session.flush()
    conversation = await _events(session).open_conversation(chat_id)
    (notice,) = await _events(session).append(
        conversation.id,
        [
            EventDraft(
                author='system',
                kind='notice',
                body={
                    **notice_body(Notice(code='runner_handover')),
                    'delivery': {'recipient': {'account': str(recipient.id)}},
                },
            ),
        ],
    )
    (delivery,) = await outbox(session).for_event(notice.id)
    assert str(delivery.plan.payload['text']).startswith('[システム]')


@pytest.mark.parametrize('locale', ['zh-TW', 'zh-CN', 'en', 'ja', 'ko'])
async def test_help_metadata_renders_at_enqueue_without_builtin_text_in_notice_params(
    session: AsyncSession,
    locale: str,
) -> None:
    from app.contracts.notices import Notice
    from app.features.notices.events import notice_body
    from app.features.notices.rendering import render_help

    session.info['localization_defaults'] = lambda: (locale, 'UTC')
    conversation = await _events(session).open_conversation(await _chat(session))
    (event,) = await _events(session).append(
        conversation.id,
        [
            EventDraft(
                kind='notice',
                author='system',
                body={
                    **notice_body(Notice(code='command.help_heading')),
                    'delivery': {
                        'help': {
                            'builtins': ['help', 'language', 'timezone'],
                            'scoped': [['personal', '**verbatim**']],
                            'hint': True,
                        },
                    },
                },
            ),
        ],
    )
    (delivery,) = await outbox(session).for_event(event.id)
    assert delivery.plan.payload['text'] == render_help(
        ('help', 'language', 'timezone'),
        (('personal', '**verbatim**'),),
        locale,
        hint=True,
    )
    assert delivery.plan.payload['entities'] == []
    assert delivery.plan.payload['disable_notification'] is True
    assert isinstance(event.body, dict)
    assert event.body['params'] == {}
    assert 'text' not in event.body


async def test_every_outbound_delivery_has_a_committed_event(
    session: AsyncSession,
) -> None:
    await queued(session, count=2)
    assert await session.scalar(
        select(func.count())
        .select_from(EventMessageRecord)
        .where(EventMessageRecord.direction == 'out'),
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventMessageRecord)
            .outerjoin(EventRecord, EventRecord.id == EventMessageRecord.event_id)
            .where(EventMessageRecord.direction == 'out', EventRecord.id.is_(None)),
        )
        == 0
    )


@pytest.mark.parametrize('missing_event', [None, UUID(int=999999)])
async def test_outbound_delivery_cannot_reference_a_missing_event(
    session: AsyncSession,
    missing_event: UUID | None,
) -> None:
    _, _, _, rows = await queued(session)
    row = await session.get(EventMessageRecord, rows[0].id)
    assert row is not None
    values = {
        column.name: getattr(row, column.name)
        for column in EventMessageRecord.__table__.columns
    }
    values.update(id=uuid4(), event_id=missing_event)
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(insert(EventMessageRecord).values(values))


async def test_only_system_replies_quote_the_message_they_answer(
    session: AsyncSession,
) -> None:
    _, event, _, _ = await queued(session)
    repository = outbox(session)
    incoming = (
        await _events(session).append(
            event.conversation_id,
            [EventDraft(author='user', actor_external_id='tester')],
        )
    )[0]
    await repository.received(incoming.id, '9')
    answer, notice = await _events(session).append(
        event.conversation_id,
        [
            EventDraft(author='agent', agent='helper', reply_to_id=incoming.id),
            EventDraft(author='system', reply_to_id=incoming.id),
        ],
    )
    payloads = list[dict[str, JsonValue]]()
    for source in (answer, notice):
        rows = await repository.for_event(source.id) or await repository.enqueue(
            source.id,
            (DeliveryPlan(operation='message', payload={'text': 'reply'}),),
        )
        payloads.append(await repository.prepare(rows[0]))
    assert 'reply_parameters' not in payloads[0]
    assert payloads[1]['reply_parameters'] == {
        'message_id': '9',
        'allow_sending_without_reply': True,
    }


async def test_only_new_messages_name_the_topic_they_go_to(
    session: AsyncSession,
) -> None:
    chat, repository = await _chat(session), outbox(session)
    topic = await _events(session).open_conversation(chat, '9')
    said, changed, file, foreign = [
        (await _events(session).append(place.id, [draft]))[0]
        for place, draft in (
            (topic, EventDraft(author='agent', agent='helper')),
            (topic, EventDraft(author='system')),
            (topic, EventDraft(author='system')),
            (
                await _events(session).open_conversation(chat, 'plants'),
                EventDraft(author='system'),
            ),
        )
    ]

    async def payload(event: Event, plan: DeliveryPlan) -> dict[str, JsonValue]:
        rows = await repository.for_event(event.id) or await repository.enqueue(
            event.id,
            (plan,),
        )
        return await repository.prepare(rows[0])

    text = DeliveryPlan(operation='message', payload={'text': 'hi'})
    assert (await payload(said, text))['message_thread_id'] == 9
    upload = DeliveryPlan(operation='artifact', payload={'name': 'a.pdf', 'size': 1})
    assert (await payload(file, upload))['message_thread_id'] == 9
    await session.execute(
        update(EventMessageRecord)
        .where(EventMessageRecord.event_id == said.id)
        .values(status='sent', external_message_id='5'),
    )
    edit = DeliveryPlan(
        operation='edit',
        target_part=0,
        payload={'text': 'hello', '_target_event': str(said.id)},
    )
    assert 'message_thread_id' not in await payload(changed, edit)
    # NOTE: an HTTP client may name a topic Telegram cannot have
    with pytest.raises(DeliveryError, match='ThreadInvalid'):
        await payload(foreign, text)
