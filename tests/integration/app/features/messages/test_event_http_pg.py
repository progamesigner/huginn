import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Literal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.config import DefaultsConfig
from app.features.agents.entities import TurnPlan, TurnRequest
from app.features.blobs.config import BlobsConfig
from app.features.channels.config import ChannelConfig, ChannelConfigList
from app.features.channels.registry import CommandRegistry
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.services import ConversationTranscriptStore
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.identities.entities import AnonymousPrincipal
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import (
    CreateEvent,
    EventReceipt,
    EventTarget,
    Revision,
)
from app.features.messages.events import EventHTTP
from app.features.messages.repositories import PushRepository
from app.features.messages.sources.sqlalchemy import PushRecord
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from lib.temporal import ClockManager
from tests.helpers.blobs import MemoryBlobs
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables
from tests.helpers.redis import FakeClient, make_redis

pytestmark = pytest.mark.integration


def http_service(session: AsyncSession, channel: str | None = None) -> EventHTTP:
    mapped_tables()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        async with session.begin_nested():
            yield session

    @asynccontextmanager
    async def reading() -> AsyncGenerator[AsyncSession]:
        yield session

    database = MagicMock()
    database.transaction = transaction
    database.session = reading
    clock, guid = ClockManager(), GUIDManager()
    blobs = MemoryBlobs()
    config = HuginnConfig(
        sections={'blobs': BlobsConfig(), 'defaults': DefaultsConfig()},
    )
    if channel is not None:
        config.sections['channels'] = ChannelConfigList(
            {channel: ChannelConfig(kind='telegram')},
        )
        session.info['outbox_delivery'] = lambda value: value == channel
    transcript = ConversationTranscriptStore(
        database,
        guid,
        clock,
        MagicMock(),
        config,
        blobs,
        logger=make_logger(),
    )
    turns = MagicMock()

    async def plan(request: TurnRequest) -> TurnPlan:
        return TurnPlan(
            request=request.model_copy(
                update={'policy': request.policy.model_copy(update={'agent': 'scout'})},
            ),
            origin=RunOrigin(
                agent='scout',
                actor='http:alice',
                channel=request.channel,
                chat=request.chat,
            ),
            timeout_s=60,
        )

    turns.plan = AsyncMock(side_effect=plan)
    turns.handle = AsyncMock()
    identities = MagicMock()
    identities.resolve = AsyncMock(
        return_value=AnonymousPrincipal(
            provider='http',
            realm='web',
            external_user_id='alice',
        ),
    )
    intake = MagicMock()
    intake.take = AsyncMock(return_value=())
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    return EventHTTP(
        database,
        guid,
        clock,
        config,
        identities,
        InteractionAnchorService(guid, clock),
        intake,
        blobs,
        make_redis(FakeClient()),
        turns,
        transcript,
        LocalRuns(database, guid, clock),
        stream,
        CommandRegistry(),
        logger=make_logger(),
    )


async def answer_next(service: EventHTTP, session: AsyncSession) -> bool:
    queue = TurnRepository(session, service.guid)
    turn = await queue.claim(service.clock.now(), topic=True, sources=('http:',))
    if turn is None:
        return False
    await service.answer(turn)
    await queue.end(turn, None, service.clock.now())
    return True


def principal(user: str | None = None) -> EventPrincipal:
    return EventPrincipal(
        ApiClient(
            key='events-' + uuid4().hex,
            agents=frozenset({'scout'}),
            agent='scout',
            asserted_user=user,
            run_executors=frozenset(),
        ),
    )


async def test_event_author_and_receipt_are_atomic_and_replay_does_not_append(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    for user, author in ((None, 'service'), ('alice', 'user')):
        caller = principal(user)
        body = CreateEvent(
            text='accepted',
            target=EventTarget(channel='http', chat=uuid4().hex),
        )
        first, replayed = await service.create(body, caller, 'one')
        again, repeated = await service.create(body, caller, 'one')
        assert not replayed
        assert repeated
        assert first.event.author == author
        assert again.event.id == first.event.id
        assert body.target is not None
        row = await session.scalar(
            select(PushRecord).where(
                PushRecord.idempotency_key == 'one',
                PushRecord.api_key
                == service.namespace(
                    caller,
                    'create',
                    '',
                ),
            ),
        )
        assert row is not None
        assert row.status == 'sent'
        saved = EventReceipt.model_validate(row.receipt)
        assert saved.version == 1
        assert saved.event.id == first.event.id
        assert (
            await session.scalar(
                select(func.count())
                .select_from(EventRecord)
                .where(EventRecord.id == first.event.id),
            )
            == 1
        )


async def test_respond_reuses_the_committed_input_and_run_on_replay(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal('alice')
    body = CreateEvent(
        text='answer me',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    first, _ = await service.create(body, caller, 'respond')
    assert first.run is not None
    assert await answer_next(service, session)
    assert isinstance(service.turns, MagicMock)
    handler = service.turns.handle
    assert handler.await_args is not None
    accepted = handler.await_args.args[0]
    assert accepted.execution.run_id == first.run.id
    assert accepted.input_events == (first.event.id,)
    assert (
        accepted.execution.first_seq
        == accepted.execution.last_input_seq
        == first.event.seq
    )
    again, repeated = await service.create(body, caller, 'respond')
    assert repeated
    assert again.run is not None
    assert again.run.id == first.run.id
    assert handler.await_count == 1
    stored = await session.get(EventRecord, first.event.id)
    assert stored is not None
    assert stored.agent_run_id == first.run.id
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.agent_run_id == first.run.id),
        )
        == 1
    )


async def test_acceptance_failure_rolls_back_input_run_and_receipt(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = http_service(session)
    caller = principal()
    before_events = await session.scalar(select(func.count()).select_from(EventRecord))
    before_runs = await session.scalar(select(func.count()).select_from(AgentRunRecord))
    assert before_events is not None
    assert before_runs is not None
    original = PushRepository.finish

    async def fail(
        self: PushRepository,
        api_key: str,
        key: str,
        receipt: EventReceipt,
        now: datetime,
    ) -> None:
        await original(self, api_key, key, receipt, now)
        raise RuntimeError('crash before commit')

    body = CreateEvent(
        text='rollback',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    monkeypatch.setattr(PushRepository, 'finish', fail)
    with pytest.raises(RuntimeError, match='crash before commit'):
        await service.create(body, caller, 'crash')
    assert (
        await session.scalar(select(func.count()).select_from(EventRecord))
        == before_events
    )
    assert (
        await session.scalar(select(func.count()).select_from(AgentRunRecord))
        == before_runs
    )
    assert (
        await session.scalar(
            select(PushRecord.id).where(PushRecord.idempotency_key == 'crash'),
        )
        is None
    )
    monkeypatch.setattr(PushRepository, 'finish', original)
    accepted, replayed = await service.create(body, caller, 'crash')
    assert await answer_next(service, session)
    assert not replayed
    assert accepted.run is not None
    assert isinstance(service.turns, MagicMock)
    service.turns.handle.assert_awaited_once()
    assert (
        await session.scalar(select(func.count()).select_from(EventRecord))
        == before_events + 1
    )
    assert (
        await session.scalar(select(func.count()).select_from(AgentRunRecord))
        == before_runs + 1
    )
    retried, replayed = await service.create(body, caller, 'crash')
    assert replayed
    assert retried == accepted
    service.turns.handle.assert_awaited_once()


async def test_service_mutations_use_owner_snapshots_after_closure(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal()
    receipt, _ = await service.create(
        CreateEvent(
            text='before',
            target=EventTarget(channel='http', chat=uuid4().hex),
        ),
        caller,
        None,
    )
    root = receipt.event.id
    await EventRepository(session, service.guid, service.clock).end_conversation(
        receipt.event.conversation_id,
    )
    revision, _ = await service.mutate(
        root,
        caller,
        'revision',
        Revision(text='after'),
        key='edit',
    )
    assert revision.event.kind == 'revision'
    assert revision.event.target_id == root
    stored = await session.get(EventRecord, root)
    assert stored is not None
    assert isinstance(stored.body, dict)
    assert stored.body['text'] == 'before'
    changed = await session.get(EventRecord, revision.event.id)
    assert changed is not None
    assert isinstance(changed.body, dict)
    owner = changed.body['owner']
    assert isinstance(owner, dict)
    content = owner['content']
    assert isinstance(content, dict)
    assert content['text'] == 'after'
    retracted, _ = await service.mutate(root, caller, 'retraction', key='delete')
    assert retracted.event.kind == 'retraction'
    again, replayed = await service.mutate(root, caller, 'retraction', key='delete')
    assert replayed
    assert again.event.id == retracted.event.id


async def test_card_replacement_and_cancellation_keep_the_original_root(
    session: AsyncSession,
) -> None:
    from app.contracts.channels import ActionButton
    from app.features.conversations.repositories.ownership import load_owned
    from app.features.interactions.repositories import InteractionRepository

    service = http_service(session)
    caller = principal()
    card, _ = await service.create(
        CreateEvent(
            kind='card',
            text='Choose',
            target=EventTarget(channel='http', chat=uuid4().hex),
            actions=(ActionButton(label='Yes', kind='decision', value='yes'),),
        ),
        caller,
        'card',
    )
    original = card.event.interaction_id
    assert original is not None
    amended, _ = await service.mutate(
        card.event.id,
        caller,
        'revision',
        Revision(text='Choose again'),
    )
    assert amended.event.interaction_id == original
    repository = InteractionRepository(session, service.guid, service.anchors)
    assert (await repository.get(original)).prompt == 'Choose again'
    replaced, _ = await service.mutate(
        card.event.id,
        caller,
        'revision',
        Revision(actions=(ActionButton(label='No', kind='decision', value='no'),)),
    )
    assert replaced.event.seq == amended.event.seq + 2
    revisions = list(
        await session.scalars(
            select(EventRecord).where(
                EventRecord.conversation_id == card.event.conversation_id,
                EventRecord.target_id == card.event.id,
                EventRecord.kind == 'revision',
                EventRecord.seq > amended.event.seq,
            ),
        ),
    )
    assert [row.id for row in revisions] == [replaced.event.id]
    assert revisions[0].author == 'service'
    current = replaced.event.interaction_id
    assert current is not None
    assert current != original
    assert (await repository.get(original)).status == 'cancelled'
    assert (await repository.get(current)).conversation_id == card.event.conversation_id
    cancelled, _ = await service.mutate(
        current,
        caller,
        'cancellation',
        label='Merged',
        key='cancel',
    )
    again, noop = await service.mutate(current, caller, 'cancellation')
    assert noop
    assert again.event.id == cancelled.event.id
    assert cancelled.event.target_id == card.event.id
    root = await session.get(EventRecord, card.event.id)
    assert root is not None
    owned, _ = await load_owned(session, root, service.guid)
    assert owned.closed_label == 'Merged'
    assert (await repository.get(current)).status == 'cancelled'


@pytest.mark.parametrize('terminal', ['resolved', 'consumed', 'expired'])
async def test_cancellation_refuses_a_terminal_card(
    session: AsyncSession,
    terminal: str,
) -> None:
    from app.contracts.channels import ActionButton
    from app.features.interactions.exceptions import InteractionRefusedError
    from app.features.interactions.sources.sqlalchemy import InteractionRecord

    service = http_service(session)
    caller = principal()
    card, _ = await service.create(
        CreateEvent(
            kind='card',
            text='Choose',
            target=EventTarget(channel='http', chat=uuid4().hex),
            actions=(ActionButton(label='Yes', kind='decision', value='yes'),),
        ),
        caller,
        None,
    )
    row = await session.get(InteractionRecord, card.event.interaction_id)
    assert row is not None
    row.status = terminal
    await session.flush()
    with pytest.raises(InteractionRefusedError):
        await service.mutate(row.id, caller, 'cancellation', key='refused')
    assert (
        await session.scalar(
            select(PushRecord.id).where(PushRecord.idempotency_key == 'refused'),
        )
        is None
    )


async def test_user_reaction_removal_is_actor_scoped_and_enqueues_an_empty_list(
    session: AsyncSession,
) -> None:
    from app.features.conversations.repositories.delivery import DeliveryRepository

    channel = 'event-reactions-' + uuid4().hex
    service = http_service(session, channel)
    owner = principal()
    receipt, _ = await service.create(
        CreateEvent(
            text='react here',
            target=EventTarget(channel=channel, chat=uuid4().hex),
        ),
        owner,
        None,
    )
    alice = EventPrincipal(replace(owner.client, asserted_user='alice'))
    bob = EventPrincipal(replace(owner.client, asserted_user='bob'))
    assert isinstance(service.identities, MagicMock)
    service.identities.resolve.side_effect = lambda provider, realm, external: (
        AnonymousPrincipal(provider=provider, realm=realm, external_user_id=external)
    )
    added, _ = await service.mutate(
        receipt.event.id,
        alice,
        'reaction',
        emoji='👍',
        key='add',
    )
    assert added.event.author == 'user'
    assert added.receipt is not None
    assert added.receipt.delivery_status == 'pending'
    untouched, noop = await service.mutate(receipt.event.id, bob, 'reaction')
    assert noop
    assert untouched.event.id == receipt.event.id
    removed, _ = await service.mutate(receipt.event.id, alice, 'reaction', key='remove')
    deliveries = await DeliveryRepository(session, service.guid).for_event(
        removed.event.id,
    )
    assert len(deliveries) == 1
    assert deliveries[0].plan.payload['reaction'] == []
    again, noop = await service.mutate(receipt.event.id, alice, 'reaction')
    assert noop
    assert again.event.id == removed.event.id


@pytest.mark.parametrize('status', ['sent', 'failed'])
async def test_event_replay_refreshes_saved_delivery_without_appending(
    session: AsyncSession,
    status: str,
) -> None:
    from app.features.conversations.sources.sqlalchemy import EventMessageRecord
    from app.features.messages.receipts import MessageReceipts

    channel = 'event-receipt-' + uuid4().hex
    service = http_service(session, channel)
    caller = principal('alice')
    body = CreateEvent(
        text='deliver',
        target=EventTarget(channel=channel, chat=uuid4().hex),
    )
    first, _ = await service.create(body, caller, 'receipt')
    assert first.receipt is not None
    assert first.receipt.delivery_status == 'pending'
    row = await session.scalar(
        select(EventMessageRecord).where(EventMessageRecord.event_id == first.event.id),
    )
    assert row is not None
    row.status = status
    if status == 'sent':
        row.external_message_id = '42'
    await session.flush()
    await MessageReceipts(service.guid).settled(session, first.event.id)
    replayed, replay = await service.create(body, caller, 'receipt')
    assert replay
    assert replayed.event.id == first.event.id
    assert replayed.receipt is not None
    assert replayed.receipt.delivery_status == status
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventMessageRecord)
            .where(EventMessageRecord.event_id == first.event.id),
        )
        == 1
    )


async def test_routing_uses_the_conversation_bound_at_acceptance(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal('alice')
    target = EventTarget(channel='http', chat=uuid4().hex)
    first, _ = await service.create(
        CreateEvent(text='first', target=target),
        caller,
        None,
    )
    await EventRepository(session, service.guid, service.clock).end_conversation(
        first.event.conversation_id,
    )
    receipt, _ = await service.create(
        CreateEvent(text='raced', respond=True, target=target),
        caller,
        'race',
    )
    assert receipt.event.conversation_id != first.event.conversation_id
    assert await answer_next(service, session)
    assert isinstance(service.turns, MagicMock)
    request = service.turns.plan.await_args.args[0]
    assert request.conversation_id == receipt.event.conversation_id


async def test_attempt_messages_are_bound_to_an_active_lease_and_keep_agent_authorship(
    session: AsyncSession,
) -> None:
    from datetime import timedelta

    from app.contracts.auth import ApiMessageTarget
    from app.core.exceptions import UnauthorizedError
    from app.features.messages.exceptions import ForbiddenTargetError
    from app.features.runs.entities import RunSpec
    from app.features.runs.repositories.repository import RunRepository
    from app.features.runs.sources.sqlalchemy import (
        AgentRunAttemptRecord,
        AgentRunRecord,
    )

    service = http_service(session)
    channel, chat, executor = (
        'attempt-' + uuid4().hex,
        uuid4().hex,
        uuid4().hex + '/codex/default',
    )
    repository = RunRepository(session, service.guid)
    await repository.create(
        RunSpec(kind='work', executors=(executor,), payload={}, origin=(channel, chat)),
        'agent:scout',
        None,
        service.clock.now(),
    )
    claimed = await repository.claim(
        'test',
        (executor,),
        service.clock.now(),
        timedelta(seconds=60),
    )
    assert claimed is not None
    run = await repository.event_credential(claimed.token, service.clock.now())
    assert run is not None
    caller = EventPrincipal(
        ApiClient(
            key='attempt:' + str(run.id),
            agent='scout',
            agents=frozenset({'scout'}),
            messages=ApiMessageTarget(channel, chat),
        ),
        run,
        claimed.token,
    )
    receipt, _ = await service.create(CreateEvent(text='runner output'), caller, None)
    assert receipt.event.author == 'agent'
    assert receipt.event.conversation_id == run.conversation_id
    assert receipt.event.run_id == run.id
    with pytest.raises(ForbiddenTargetError):
        await service.create(
            CreateEvent(
                text='escape',
                target=EventTarget(channel=channel, chat='elsewhere'),
            ),
            caller,
            None,
        )
    with pytest.raises(ForbiddenTargetError):
        await service.create(CreateEvent(text='nested', respond=True), caller, None)
    record = await session.get(AgentRunRecord, run.id)
    assert record is not None
    record.status = 'cancelled'
    await session.flush()
    with pytest.raises(UnauthorizedError):
        await service.create(CreateEvent(text='cancelled'), caller, 'cancelled')
    record.status = 'running'
    attempt = await session.get(AgentRunAttemptRecord, claimed.attempt.id)
    assert attempt is not None
    attempt.lease_until = service.clock.now() - timedelta(seconds=1)
    await session.flush()
    assert await repository.event_credential(claimed.token, service.clock.now()) is None
    with pytest.raises(UnauthorizedError):
        await service.create(CreateEvent(text='expired'), caller, 'expired')
    assert (
        await session.scalar(
            select(PushRecord.id).where(PushRecord.idempotency_key == 'expired'),
        )
        is None
    )


async def test_answer_replay_ignores_transport_but_requires_the_same_actor_and_answer(
    session: AsyncSession,
) -> None:
    from datetime import timedelta

    from app.features.identities.sources.sqlalchemy import UserRecord
    from app.features.interactions.entities import (
        Choice,
        InteractionResponse,
        InteractionSpec,
    )
    from app.features.interactions.exceptions import InteractionRefusedError
    from app.features.interactions.repositories import InteractionRepository

    service = http_service(session)
    account, other = uuid4(), uuid4()
    for identifier in (account, other):
        session.add(
            UserRecord(
                id=identifier,
                handle=identifier.hex,
                display_name='Person',
                created_at=service.clock.now(),
                updated_at=service.clock.now(),
            ),
        )
    await session.flush()
    repository = InteractionRepository(session, service.guid, service.anchors)
    card, _ = await repository.create(
        'answer-' + uuid4().hex,
        uuid4().hex,
        InteractionSpec(
            kind='options',
            prompt='Choose',
            choices=(Choice(label='Yes', value='yes'),),
        ),
        service.clock.now(),
        service.clock.now() + timedelta(days=1),
    )
    response = InteractionResponse(index=0, value='yes', via='api')
    first, replayed = await repository.resolve_once(
        card.id,
        account,
        response,
        service.clock.now(),
    )
    assert not replayed
    before = await session.scalar(
        select(func.count())
        .select_from(EventRecord)
        .where(EventRecord.interaction_id == card.id),
    )
    again, replayed = await repository.resolve_once(
        card.id,
        account,
        response.model_copy(update={'via': 'button'}),
        service.clock.now(),
    )
    assert replayed
    assert again == first
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.interaction_id == card.id),
        )
        == before
    )
    for actor, answer in (
        (other, response),
        (account, InteractionResponse(text='different', via='api')),
    ):
        with pytest.raises(InteractionRefusedError):
            await repository.resolve_once(card.id, actor, answer, service.clock.now())


async def test_user_owner_mutations_and_cross_namespace_reads_are_denied(
    session: AsyncSession,
) -> None:
    from app.features.conversations.exceptions import ConversationNotFoundError
    from app.features.messages.exceptions import MessageNotFoundError

    service = http_service(session)
    owner = principal()
    first, _ = await service.create(
        CreateEvent(text='owned', target=EventTarget(channel='http', chat=uuid4().hex)),
        owner,
        None,
    )
    user = EventPrincipal(replace(owner.client, asserted_user='alice'))
    for operation in ('revision', 'retraction', 'cancellation'):
        with pytest.raises(MessageNotFoundError):
            await service.mutate(
                first.event.id,
                user,
                operation,
                Revision(text='forged'),
            )
    foreign = principal()
    with pytest.raises(ConversationNotFoundError):
        await service.get(first.event.id, foreign)


async def test_respond_keeps_linked_identity_in_the_execution_scope(
    session: AsyncSession,
) -> None:
    from app.features.identities.entities import LinkedPrincipal
    from app.features.identities.sources.sqlalchemy import UserRecord

    service = http_service(session)
    account = uuid4()
    session.add(
        UserRecord(
            id=account,
            handle=account.hex,
            display_name='Alice',
            created_at=service.clock.now(),
            updated_at=service.clock.now(),
        ),
    )
    await session.flush()
    linked = LinkedPrincipal(
        user_id=account,
        external_identity_id=uuid4(),
        handle=account.hex,
        display_name='Alice',
        memory_scope='personal',
        bindings=(('calendar', 'owner', 'alice'),),
    )
    assert isinstance(service.identities, MagicMock)
    service.identities.resolve.return_value = linked
    receipt, _ = await service.create(
        CreateEvent(
            text='respond',
            respond=True,
            target=EventTarget(channel='http', chat=uuid4().hex),
        ),
        principal('alice'),
        None,
    )
    assert await answer_next(service, session)
    assert isinstance(service.turns, MagicMock)
    accepted = service.turns.handle.await_args.args[0]
    prompt = accepted.prompts[0]
    assert prompt.actor == linked.stable_key
    assert prompt.account == str(account)
    assert prompt.handle == linked.handle
    assert prompt.memory_scope == linked.memory_scope
    assert prompt.bindings == linked.bindings
    row = await session.get(EventRecord, receipt.event.id)
    assert row is not None
    assert row.account_id == account
    assert row.api_key is None


@pytest.mark.parametrize('operation', ['revision', 'retraction', 'cancellation'])
@pytest.mark.parametrize('status', ['sent', 'failed'])
async def test_mutation_receipts_refresh_pending_delivery_without_a_second_write(
    session: AsyncSession,
    operation: Literal['revision', 'retraction', 'cancellation'],
    status: str,
) -> None:
    from app.contracts.channels import ActionButton
    from app.features.conversations.sources.sqlalchemy import EventMessageRecord

    channel = 'mutations-' + uuid4().hex
    service = http_service(session, channel)
    caller = principal()
    root, _ = await service.create(
        CreateEvent(
            kind='card',
            text='Choose',
            target=EventTarget(channel=channel, chat=uuid4().hex),
            actions=(ActionButton(label='Yes', kind='decision', value='yes'),),
        ),
        caller,
        None,
    )
    delivered = await session.scalar(
        select(EventMessageRecord).where(EventMessageRecord.event_id == root.event.id),
    )
    assert delivered is not None
    delivered.status, delivered.external_message_id = 'sent', '42'
    await session.flush()
    identifier = (
        root.event.interaction_id if operation == 'cancellation' else root.event.id
    )
    assert identifier is not None
    body = Revision(text='Changed') if operation == 'revision' else None
    first, _ = await service.mutate(identifier, caller, operation, body, key='mutation')
    assert first.receipt is not None
    assert first.receipt.anchor_id == root.event.id
    assert first.receipt.delivery_event_id == first.event.id
    assert first.receipt.status == 'committed_delivery_pending'
    assert first.event.seq == root.event.seq + 1
    row = await session.scalar(
        select(EventMessageRecord).where(EventMessageRecord.event_id == first.event.id),
    )
    assert row is not None
    row.status = status
    await session.flush()
    before = await session.scalar(
        select(func.count())
        .select_from(EventRecord)
        .where(EventRecord.conversation_id == root.event.conversation_id),
    )
    again, replayed = await service.mutate(
        identifier,
        caller,
        operation,
        body,
        key='mutation',
    )
    assert replayed
    assert again.event.id == first.event.id
    assert again.receipt is not None
    assert again.receipt.delivery_status == status
    assert again.receipt.status == (
        'committed_delivery_failed'
        if status == 'failed'
        else {
            'revision': 'updated',
            'retraction': 'deleted',
            'cancellation': 'cancelled',
        }[operation]
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.conversation_id == root.event.conversation_id),
        )
        == before
    )


async def test_create_key_cannot_be_reused_for_a_different_target(
    session: AsyncSession,
) -> None:
    from app.features.messages.exceptions import IdempotencyMismatchError

    service = http_service(session)
    caller = principal()
    await service.create(
        CreateEvent(text='first', target=EventTarget(channel='http', chat=uuid4().hex)),
        caller,
        'one-target',
    )
    before = await session.scalar(select(func.count()).select_from(EventRecord))
    with pytest.raises(IdempotencyMismatchError):
        await service.create(
            CreateEvent(
                text='first',
                target=EventTarget(channel='http', chat=uuid4().hex),
            ),
            caller,
            'one-target',
        )
    assert await session.scalar(select(func.count()).select_from(EventRecord)) == before


async def test_inline_blob_and_grant_roll_back_with_event_acceptance(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.features.agents.entities import PromptAttachment
    from app.features.blobs.services import BlobService
    from app.features.blobs.sources.sqlalchemy import BlobGrantRecord, BlobRecord

    service = http_service(session)
    service.blobs = BlobService(service.database, service.guid, service.clock)
    assert isinstance(service.intake, MagicMock)
    service.intake.take.return_value = (
        PromptAttachment(
            kind='document',
            mime='text/plain',
            data=uuid4().bytes,
            reference='inline',
            unique=uuid4().hex,
            hint='document',
            name='document.txt',
        ),
    )
    before = await session.scalar(select(func.count()).select_from(BlobRecord))
    grants = await session.scalar(select(func.count()).select_from(BlobGrantRecord))
    monkeypatch.setattr(
        PushRepository,
        'finish',
        AsyncMock(side_effect=RuntimeError('acceptance failed')),
    )
    with pytest.raises(RuntimeError, match='acceptance failed'):
        await service.create(
            CreateEvent(
                text='inline',
                target=EventTarget(channel='http', chat=uuid4().hex),
            ),
            principal(),
            'inline',
        )
    assert await session.scalar(select(func.count()).select_from(BlobRecord)) == before
    assert (
        await session.scalar(select(func.count()).select_from(BlobGrantRecord))
        == grants
    )


async def test_http_card_get_and_answer_refuse_a_foreign_key(
    session: AsyncSession,
) -> None:
    from app.contracts.channels import ActionButton
    from app.features.interactions.entities import ResponseInput
    from app.features.interactions.exceptions import InteractionNotFoundError
    from app.features.interactions.repositories import InteractionRepository
    from app.features.messages.interactions import InteractionHTTP

    service = http_service(session)
    owner, foreign = principal(), principal('alice')
    root, _ = await service.create(
        CreateEvent(
            kind='card',
            text='Private',
            target=EventTarget(channel='http', chat=uuid4().hex),
            actions=(ActionButton(label='Yes', kind='decision', value='yes'),),
        ),
        owner,
        None,
    )
    assert root.event.interaction_id is not None
    interactions = MagicMock()
    interactions.get = AsyncMock(
        side_effect=InteractionRepository(session, service.guid, service.anchors).get,
    )
    interactions.resolve_once = AsyncMock()
    http = InteractionHTTP(
        interactions,
        service.identities,
        MagicMock(),
        service.config,
    )
    assert (
        await http.get(root.event.interaction_id, owner.client)
    ).id == root.event.interaction_id
    with pytest.raises(InteractionNotFoundError):
        await http.get(root.event.interaction_id, foreign.client)
    with pytest.raises(InteractionNotFoundError):
        await http.respond(
            root.event.interaction_id,
            ResponseInput(index=0),
            foreign.client,
        )
    interactions.resolve_once.assert_not_awaited()


async def test_respond_idempotency_is_scoped_to_the_asserted_user(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal('alice')
    assert isinstance(service.identities, MagicMock)

    async def resolve(provider: str, realm: str, external: str) -> AnonymousPrincipal:
        return AnonymousPrincipal(
            provider=provider,
            realm=realm,
            external_user_id=external,
        )

    service.identities.resolve.side_effect = resolve
    body = CreateEvent(
        text='hello',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    receipts = []
    for user in ('alice', 'bob', None):
        scoped = EventPrincipal(replace(caller.client, asserted_user=user))
        receipt, replayed = await service.create(body, scoped, 'shared-key')
        assert await answer_next(service, session)
        assert not replayed
        retry, replayed = await service.create(body, scoped, 'shared-key')
        assert replayed
        assert retry == receipt
        assert receipt.run is not None
        assert receipt.run.url == f'/v1/runs/{receipt.run.id}'
        receipts.append(receipt)
    assert len({receipt.event.conversation_id for receipt in receipts}) == 3
    assert len({receipt.run.id for receipt in receipts if receipt.run}) == 3
    assert isinstance(service.turns, MagicMock)
    assert service.turns.handle.await_count == 3
    requests = [call.args[0] for call in service.turns.handle.await_args_list]
    assert len({request.channel for request in requests}) == 3
    assert len({request.chat for request in requests}) == 1
    for request in requests:
        prompt = request.prompts[0]
        assert prompt.account is None
        assert prompt.handle is None
        assert prompt.memory_scope is None
        assert prompt.bindings == ()
    assert requests[0].prompts[0].actor != requests[1].prompts[0].actor
    assert requests[2].prompts[0].actor == f'service:{caller.client.key}'
    service.identities.resolve.assert_any_await('http', caller.client.key, 'alice')
    service.identities.resolve.assert_any_await('http', caller.client.key, 'bob')
    assert service.identities.resolve.await_count == 2


async def test_respond_rejects_changed_request_without_starting_another_run(
    session: AsyncSession,
) -> None:
    from app.features.messages.exceptions import IdempotencyMismatchError

    service = http_service(session)
    caller = principal('alice')
    body = CreateEvent(
        text='hello',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    original, _ = await service.create(body, caller, 'once')
    assert await answer_next(service, session)
    with pytest.raises(IdempotencyMismatchError):
        await service.create(
            body.model_copy(update={'text': 'goodbye'}),
            caller,
            'once',
        )
    retried, replayed = await service.create(body, caller, 'once')
    assert replayed
    assert retried == original
    assert isinstance(service.turns, MagicMock)
    service.turns.handle.assert_awaited_once()


async def test_events_without_idempotency_header_append_distinct_history(
    session: AsyncSession,
) -> None:
    service = http_service(session)
    caller = principal()
    body = CreateEvent(
        text='hello',
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    first, replayed = await service.create(body, caller, None)
    second, repeated = await service.create(body, caller, None)
    assert not replayed
    assert not repeated
    assert first.event.conversation_id == second.event.conversation_id
    assert first.event.id != second.event.id
    assert second.event.seq == first.event.seq + 1
    assert first.receipt is second.receipt is None
    assert (
        await session.scalar(
            select(func.count())
            .select_from(PushRecord)
            .where(
                PushRecord.api_key == service.namespace(caller, 'create', ''),
            ),
        )
        == 0
    )


@pytest.mark.parametrize('failure', [None, 'unsent', 'uncertain', 'local', 'unknown'])
@pytest.mark.parametrize('kind', ['message', 'card'])
async def test_event_acceptance_precedes_delivery_and_replay_never_sends_again(
    session: AsyncSession,
    failure: str | None,
    kind: Literal['message', 'card'],
) -> None:

    from app.contracts.channels import (
        ActionButton,
        ChannelError,
        MessageDeliveryUncertainError,
        MessageNotSentError,
    )
    from app.features.conversations.delivery_worker import DeliveryWorker
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.interactions.sources.sqlalchemy import InteractionRecord
    from app.features.messages.receipts import MessageReceipts

    channel = 'event-send-' + uuid4().hex
    service = http_service(session, channel)
    session.info['delivery_receipts'] = MessageReceipts(service.guid).settled
    caller = principal()
    body = CreateEvent(
        kind=kind,
        actions=(ActionButton(label='Yes', kind='decision', value='yes'),)
        if kind == 'card'
        else (),
        text='hello',
        target=EventTarget(channel=channel, chat=uuid4().hex),
    )
    errors = {
        'unsent': MessageNotSentError('refused'),
        'uncertain': MessageDeliveryUncertainError('partial send'),
        'local': ChannelError('unavailable channel'),
        'unknown': RuntimeError('unknown outcome'),
    }
    send = AsyncMock(
        return_value='42',
        side_effect=errors[failure] if failure is not None else None,
    )
    worker = DeliveryWorker(service.database, service.guid, channel, send)
    repository = DeliveryRepository(session, service.guid)
    try:
        first, replayed = await service.create(body, caller, 'send-once')
        assert not replayed
        assert first.receipt is not None
        assert first.receipt.delivery_status == 'pending'
        assert first.receipt.external_message_id is None
        send.assert_not_awaited()
        saved = await session.scalar(
            select(PushRecord).where(
                PushRecord.api_key == service.namespace(caller, 'create', ''),
                PushRecord.idempotency_key == 'send-once',
            ),
        )
        assert saved is not None
        assert EventReceipt.model_validate(saved.receipt) == first
        assert len(await repository.for_event(first.event.id)) == 1
        assert await worker.deliver_once()
        send.assert_awaited_once()
        repeated, replayed = await service.create(body, caller, 'send-once')
        assert replayed
        assert repeated.event.id == first.event.id
        assert repeated.receipt is not None
        assert repeated.receipt.delivery_status == (
            'sent' if failure is None else 'failed'
        )
        assert repeated.receipt.external_message_id == (
            '42' if failure is None else None
        )
        assert len(await repository.for_event(first.event.id)) == 1
        if kind == 'card':
            assert first.event.interaction_id is not None
            interaction = await session.get(
                InteractionRecord,
                first.event.interaction_id,
            )
            assert interaction is not None
            assert interaction.status == 'pending'
            assert repeated.event.interaction_id == first.event.interaction_id
        send.assert_awaited_once()
        assert not await worker.deliver_once()
        await session.refresh(saved)
        current = EventReceipt.model_validate(saved.receipt)
        assert current.event.id == first.event.id
        assert current.receipt is not None
        assert current.receipt.delivery_status == (
            'sent' if failure is None else 'failed'
        )
    finally:
        await worker.drain()


async def test_concurrent_responders_recheck_the_key_inside_acceptance(
    session: AsyncSession,
) -> None:
    services = [http_service(session) for _ in range(4)]
    access = asyncio.Lock()
    ready = asyncio.Event()
    lookups = 0

    @asynccontextmanager
    async def reading(alias: str | None = None) -> AsyncGenerator[AsyncSession]:
        async with access:
            yield session

    @asynccontextmanager
    async def transaction(alias: str | None = None) -> AsyncGenerator[AsyncSession]:
        async with access, session.begin_nested():
            yield session

    async def miss(namespace: str, key: str | None, fingerprint: str) -> None:
        nonlocal lookups
        assert key is not None
        async with transaction() as connection:
            assert (
                await PushRepository(connection).lookup(namespace, key, fingerprint)
                is None
            )
        lookups += 1
        if lookups == len(services):
            ready.set()
        await ready.wait()

    caller = principal('alice')
    body = CreateEvent(
        text='answer once',
        respond=True,
        target=EventTarget(channel='http', chat=uuid4().hex),
    )
    for service in services:
        assert isinstance(service.database, MagicMock)
        service.database.session = reading
        service.database.transaction = transaction
        service.replay = miss
    requests = [
        asyncio.create_task(service.create(body, caller, 'same-key'))
        for service in services
    ]
    try:
        async with asyncio.timeout(10):
            answers = await asyncio.gather(*requests)
            assert await answer_next(services[0], session)
        assert sum(not repeated for _, repeated in answers) == 1
        assert len({receipt.event.id for receipt, _ in answers}) == 1
        assert len({receipt.run.id for receipt, _ in answers if receipt.run}) == 1
        handled = 0
        for service in services:
            assert isinstance(service.turns, MagicMock)
            handled += service.turns.handle.await_count
        assert handled == 1
        receipt = answers[0][0]
        assert (
            await session.scalar(
                select(func.count())
                .select_from(EventRecord)
                .where(
                    EventRecord.conversation_id == receipt.event.conversation_id,
                ),
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AgentRunRecord)
                .where(
                    AgentRunRecord.conversation_id == receipt.event.conversation_id,
                ),
            )
            == 1
        )
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)


async def test_a_topic_is_a_conversation_of_its_own_and_a_conversation_id_wins(
    session: AsyncSession,
) -> None:
    service, caller, chat = http_service(session), principal('alice'), uuid4().hex

    async def say(respond: bool = False, **place: object) -> UUID:
        target = EventTarget.model_validate(
            {'channel': 'http', 'chat': chat, **place},
        )
        body = CreateEvent(text='hi', respond=respond, target=target)
        receipt, _ = await service.create(body, caller, None)
        if respond:
            assert await answer_next(service, session)
        return receipt.event.conversation_id

    outside, plants = await say(), await say(thread_key='plants')
    assert outside != plants
    assert await say(thread_key='plants', respond=True) == plants
    assert await say(conversation_id=plants, respond=True) == plants
    assert await say(conversation_id=outside, thread_key='plants') == outside
    assert isinstance(service.turns, MagicMock)
    planned = [call.args[0] for call in service.turns.plan.await_args_list]
    assert [request.thread_key for request in planned] == ['plants', 'plants']


def test_a_request_outside_topics_keeps_its_idempotency_fingerprint() -> None:
    from app.features.messages.interactions import CreateInteraction

    assert 'thread_key' not in EventTarget(channel='http', chat='c').model_dump()
    asked = CreateInteraction(kind='ask_user', prompt='Why?')
    assert 'thread_key' not in asked.model_dump(mode='json')


async def test_run_detail_reports_the_model_that_completed_the_answer(
    session: AsyncSession,
) -> None:
    from app.features.runs.entities import ADMIN, AnsweringModel
    from app.features.runs.repositories import RunRepository

    service = http_service(session)
    assert isinstance(service.turns, MagicMock)

    async def answer(request: TurnRequest, reply: object) -> None:
        assert request.execution is not None
        answering = {'provider': 'p', 'model': 'fallback', 'effort': 'low'}
        execution = request.execution.model_copy(update={'answering': answering})
        await service.transcript.output(execution, 'scout', 'done')

    service.turns.handle.side_effect = answer
    receipt, _ = await service.create(
        CreateEvent(
            text='hello',
            respond=True,
            target=EventTarget(channel='http', chat=uuid4().hex),
        ),
        principal(),
        None,
    )
    assert receipt.run is not None
    assert await answer_next(service, session)
    detail = await RunRepository(session, service.guid).detail(ADMIN, receipt.run.id)
    assert detail is not None
    assert detail.answering == AnsweringModel(
        provider='p',
        model='fallback',
        effort='low',
    )


async def test_http_takeover_preserves_only_public_model_options(
    session: AsyncSession,
) -> None:
    from app.contracts.runs import TURN_LEASE
    from app.features.runs.entities import ADMIN
    from app.features.runs.repositories import RunRepository
    from tests.helpers.http_api import model_config

    service = http_service(session)
    service.config = model_config()
    caller = principal('alice')
    model = 'gateway/vendor/model'
    caller = replace(caller, client=replace(caller.client, models=(model,)))
    receipt, _ = await service.create(
        CreateEvent(
            text='private',
            respond=True,
            model=model,
            effort='none',
            target=EventTarget(channel='http', chat=uuid4().hex),
        ),
        caller,
        'takeover',
    )
    assert receipt.run is not None
    runs = RunRepository(session, service.guid)
    queue = TurnRepository(session, service.guid)
    now = service.clock.now()
    first = await queue.claim(now, topic=True, sources=('http:',))
    assert first is not None
    detail = await runs.detail(ADMIN, receipt.run.id)
    assert detail is not None
    assert detail.run.payload == {'model': model, 'effort': 'none'}
    retry = await queue.claim(now + TURN_LEASE, topic=True, sources=('http:',))
    assert retry is not None
    assert retry.abandoned
    await service.answer(retry)
    await queue.end(retry, None, now + TURN_LEASE)
    assert isinstance(service.turns, MagicMock)
    accepted = service.turns.handle.await_args.args[0]
    assert (accepted.model, accepted.effort) == (model, 'none')
    final = await runs.detail(ADMIN, receipt.run.id)
    assert final is not None
    assert final.run.payload == detail.run.payload
    assert final.run.status == 'succeeded'


async def test_routed_effort_is_checked_before_the_worker_calls_the_agent(
    session: AsyncSession,
) -> None:
    from app.contracts.auth import ApiRouting
    from app.features.messages.exceptions import InvalidModelOptionsError
    from tests.helpers.http_api import model_config

    service = http_service(session)
    service.config = model_config()
    caller = principal()
    caller = replace(
        caller,
        client=replace(caller.client, agent=None, routing=ApiRouting(fallback='scout')),
    )
    receipt, _ = await service.create(
        CreateEvent(
            text='hello',
            respond=True,
            effort='max',
            target=EventTarget(channel='http', chat=uuid4().hex),
        ),
        caller,
        None,
    )
    assert receipt.run is not None
    assert isinstance(service.turns, MagicMock)
    service.turns.plan.assert_not_awaited()
    with pytest.raises(InvalidModelOptionsError):
        await answer_next(service, session)
    service.turns.handle.assert_not_awaited()


async def test_group_membership_history_and_run_ownership(
    session: AsyncSession,
) -> None:
    from app.features.agents.config import AgentConfig, AgentConfigList
    from app.features.conversations.exceptions import ConversationNotFoundError
    from app.features.messages.exceptions import (
        ForbiddenAgentError,
        ForbiddenTargetError,
    )
    from app.features.runs.endpoints import _scope
    from app.features.runs.repositories.repository import RunRepository

    service = http_service(session)
    service.config.sections['agents'] = AgentConfigList(
        {name: AgentConfig(description='public') for name in ('scout', 'guide')},
    )
    owner = replace(principal('alice').client, agents=frozenset({'scout', 'guide'}))
    member = replace(owner, asserted_user='bob')
    group = service.history(session, owner)
    guest = service.history(session, member)
    with pytest.raises(ForbiddenTargetError):
        await service.history(
            session,
            replace(owner, asserted_user=None),
        ).create_group()
    created = await group.create_group()
    target = EventTarget(channel='http-group', chat=str(created.id))
    assert created.target.chat == target.chat
    body = CreateEvent(target=target, text='hello')
    with pytest.raises(ConversationNotFoundError):
        await service.create(body, EventPrincipal(member), None)
    await group.set_member(created.id, 'bob', present=True)
    await group.set_member(created.id, 'bob', present=True)
    with pytest.raises(ConversationNotFoundError):
        await guest.set_member(created.id, 'carol', present=True)
    with pytest.raises(ConversationNotFoundError):
        await guest.close(created.id)
    with pytest.raises(ConversationNotFoundError):
        await service.history(session, principal('bob').client).get(created.id)
    first, _ = await service.create(body, EventPrincipal(owner), None)
    with pytest.raises(ForbiddenAgentError):
        await service.create(
            body.model_copy(update={'agent': 'other'}),
            EventPrincipal(member),
            None,
        )
    ask = CreateEvent(
        target=target,
        text='question',
        agent='guide',
        respond=True,
        discuss=True,
    )
    second, _ = await service.create(ask, EventPrincipal(member), 'request')
    assert second.run is not None
    run = await session.get(AgentRunRecord, second.run.id)
    assert run is not None
    assert isinstance(run.payload, dict)
    request = TurnRequest.model_validate(run.payload['request'], strict=False)
    assert request.group
    assert request.discussion == ('guide', 'scout')
    assert request.policy.agent == 'guide'
    page = await guest.events(created.id, 1)
    assert page.next_cursor
    assert page.data == [first.event]
    assert (await guest.events(created.id, 1, page.next_cursor)).data == [second.event]
    assert first.event.author_name != second.event.author_name
    assert (await group.events(created.id, 5)).data == [first.event, second.event]
    runs = RunRepository(session, service.guid)
    assert await runs.cancel(_scope(owner), run.id, service.clock.now()) is None
    assert await runs.cancel(_scope(member), run.id, service.clock.now()) is not None
    detail = await runs.detail(_scope(member), run.id)
    assert detail is not None
    assert detail.run.payload == {}
    await group.set_member(created.id, 'bob', present=False)
    assert await runs.detail(_scope(member), run.id) is None
    with pytest.raises(ConversationNotFoundError):
        await guest.events(created.id, 5)
    with pytest.raises(ConversationNotFoundError):
        await service.create(ask, EventPrincipal(member), 'request')


async def test_group_history_excludes_internal_events_and_private_replies(
    session: AsyncSession,
) -> None:
    from app.features.conversations.events import EventDraft
    from app.features.messages.exceptions import MessageNotFoundError

    service = http_service(session)
    caller = principal('reader')
    history = service.history(session, caller.client)
    group = await history.create_group()
    events = await EventRepository(session, service.guid, service.clock).append(
        group.id,
        [
            EventDraft(
                author='system',
                kind='summary',
                body={'text': 'private summary'},
            ),
            EventDraft(
                author='agent',
                agent='scout',
                body={'text': 'hidden', 'sensitive': True},
            ),
            EventDraft(author='agent', agent='other', body={'text': 'unavailable'}),
            EventDraft(author='agent', agent='scout', body={'text': 'public reply'}),
        ],
    )
    page = await history.events(group.id, 1)
    assert [event.seq for event in page.data] == [4]
    assert page.data[0].author_name == 'scout'
    assert page.data[0].content == {'text': 'public reply'}
    for hidden in events[:-1]:
        with pytest.raises(MessageNotFoundError):
            await service.get(hidden.id, caller)
    assert (await service.get(events[-1].id, caller)).event == page.data[0]


async def test_group_discussion_requires_two_allowed_model_agents(
    session: AsyncSession,
) -> None:
    from app.features.agents.config import AgentConfig, AgentConfigList, ToolRef
    from app.features.messages.exceptions import ForbiddenAgentError

    service = http_service(session)
    caller = principal('reader')
    group = await service.history(session, caller.client).create_group()
    ask = CreateEvent(
        target=EventTarget(channel='http-group', chat=str(group.id)),
        text='question',
        respond=True,
        agent='scout',
        discuss=True,
    )
    with pytest.raises(ForbiddenAgentError):
        await service.create(ask, caller, None)
    service.config.sections['agents'] = AgentConfigList(
        {
            'scout': AgentConfig(description='public'),
            'guide': AgentConfig(
                description='restricted',
                tools=(ToolRef(name='private'),),
            ),
        },
    )
    both = EventPrincipal(replace(caller.client, agents=frozenset({'scout', 'guide'})))
    with pytest.raises(ForbiddenAgentError):
        await service.create(ask, both, None)
    with pytest.raises(ForbiddenAgentError):
        await service.create(
            ask.model_copy(update={'discuss': False, 'reply_all': True}),
            both,
            None,
        )
    names = ('scout', 'guide', *(f'helper{i}' for i in range(7)))
    service.config.sections['agents'] = AgentConfigList(
        dict.fromkeys(names, AgentConfig(description='public')),
    )
    too_many = EventPrincipal(replace(caller.client, agents=frozenset(names)))
    with pytest.raises(ForbiddenAgentError):
        await service.create(ask, too_many, None)
    with pytest.raises(ForbiddenAgentError):
        await service.create(
            ask.model_copy(update={'participants': ('scout', 'guide')}),
            caller,
            None,
        )
    assert (await service.history(session, caller.client).get(group.id)).last_seq == 0
