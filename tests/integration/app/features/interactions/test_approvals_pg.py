import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import delete, select, update

from app.features.conversations.sources.sqlalchemy import ConversationRecord
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.approvals import ApprovalService, payload_digest
from app.features.interactions.sources.sqlalchemy import (
    InteractionApprovalRecord,
    InteractionRecord,
)
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_PAYLOAD: dict[str, JsonValue] = {
    'kind': 'publish',
    'options': {'notify': True, 'copies': 1e20},
}


@pytest.fixture
async def proposal(
    database_url: str,
) -> AsyncIterator[tuple[DatabaseManager, FakeClock, UUID, UUID]]:
    database = DatabaseManager({None: database_url})
    clock = FakeClock()
    now = clock.now()
    account, conversation, interaction = uuid4(), uuid4(), uuid4()

    async with database.transaction() as session:
        session.add(
            UserRecord(
                id=account,
                handle=account.hex,
                display_name='Person',
                created_at=now,
                updated_at=now,
            ),
        )
        session.add(
            ConversationRecord(
                id=conversation,
                channel='assistant',
                chat_id=account.hex,
                created_at=now,
                updated_at=now,
            ),
        )
        await session.flush()
        session.add(
            InteractionRecord(
                id=interaction,
                conversation_id=conversation,
                account_id=account,
                kind='propose_action',
                status='resolved',
                prompt='Publish?',
                action_payload=_PAYLOAD,
                payload_digest=payload_digest(_PAYLOAD),
                response={'via': 'button', 'index': 0, 'value': 'approve'},
                resolved_by_account_id=account,
                expires_at=now + timedelta(minutes=1),
                resolved_at=now,
                created_at=now,
                updated_at=now,
            ),
        )
    try:
        yield database, clock, account, interaction
    finally:
        async with database.transaction() as session:
            await session.execute(
                delete(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.interaction_id == interaction,
                ),
            )
            await session.execute(
                delete(ConversationRecord).where(ConversationRecord.id == conversation),
            )
            await session.execute(delete(UserRecord).where(UserRecord.id == account))
        await database.dispose()


def test_payload_digest_is_deterministic_and_rejects_nonfinite_values() -> None:
    assert payload_digest(_PAYLOAD) == payload_digest(
        {'options': {'copies': 1e20, 'notify': True}, 'kind': 'publish'},
    )
    assert payload_digest({'value': True}) != payload_digest({'value': 1})
    assert payload_digest({'values': [1, 2]}) != payload_digest({'values': [2, 1]})
    for nonfinite in (float('nan'), float('inf'), float('-inf')):
        with pytest.raises(ValueError, match='Out of range float'):
            payload_digest({'nested': [nonfinite]})


async def test_only_one_issuer_and_consumer(
    proposal: tuple[DatabaseManager, FakeClock, UUID, UUID],
) -> None:
    database, clock, account, interaction = proposal
    services = [ApprovalService(database, clock, GUIDManager()) for _ in range(8)]
    tokens = await asyncio.gather(
        *(service.issue(interaction, account, _PAYLOAD) for service in services),
    )
    (token,) = [item for item in tokens if item is not None]
    assert await services[0].issue(interaction, account, _PAYLOAD) is None
    async with database.session() as session:
        approval = (
            await session.scalars(
                select(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.interaction_id == interaction,
                ),
            )
        ).one()
        assert approval.token_hash == hashlib.sha256(token.encode()).digest()
        assert approval.approver_account_id == account
        assert approval.payload_digest == payload_digest(_PAYLOAD)
        assert approval.consumed_at is None

    clock.advance(timedelta(seconds=1))
    results = await asyncio.gather(
        *(
            service.consume(interaction, account, _PAYLOAD, token)
            for service in services
        ),
    )
    assert sum(results) == 1
    assert await services[0].issue(interaction, account, _PAYLOAD) is None
    assert not await services[0].consume(interaction, account, _PAYLOAD, token)
    async with database.session() as session:
        stored = await session.get(InteractionRecord, interaction)
        redeemed = await session.get(InteractionApprovalRecord, approval.id)
        assert stored is not None
        assert redeemed is not None
        assert stored.status == 'consumed'
        assert stored.updated_at == clock.now()
        assert stored.consumed_at == redeemed.consumed_at == clock.now()


@pytest.mark.parametrize(
    'changes',
    [
        {'kind': 'ask_user'},
        {'status': 'pending'},
        {'status': 'cancelled'},
        {'resolved_by_account_id': None},
        {'response': 'approve'},
        {'response': {'via': 'button', 'index': 0, 'value': 'decline'}},
        {'response': {'via': 'api', 'index': 0, 'value': 'approve'}},
        {'response': {'via': 'button', 'index': 1, 'value': 'approve'}},
        {'response': {'via': 'button', 'index': False, 'value': 'approve'}},
        {
            'action_payload': {
                'kind': 'publish',
                'options': {'notify': 1, 'copies': 1e20},
            },
        },
        {'payload_digest': b'other'},
    ],
)
async def test_issue_requires_an_approved_matching_proposal(
    proposal: tuple[DatabaseManager, FakeClock, UUID, UUID],
    changes: dict[str, object],
) -> None:
    database, clock, account, interaction = proposal
    service = ApprovalService(database, clock, GUIDManager())
    async with database.transaction() as session:
        await session.execute(
            update(InteractionRecord)
            .where(InteractionRecord.id == interaction)
            .values(**changes),
        )
    assert await service.issue(interaction, account, _PAYLOAD) is None


async def test_approval_is_bound_to_interaction_account_and_payload(
    proposal: tuple[DatabaseManager, FakeClock, UUID, UUID],
) -> None:
    database, clock, account, interaction = proposal
    service = ApprovalService(database, clock, GUIDManager())
    wrong_payload: dict[str, JsonValue] = {'kind': 'unpublish'}
    assert await service.issue(interaction, uuid4(), _PAYLOAD) is None
    assert await service.issue(interaction, account, wrong_payload) is None
    token = await service.issue(interaction, account, _PAYLOAD)
    assert token is not None

    assert not await service.consume(uuid4(), account, _PAYLOAD, token)
    assert not await service.consume(interaction, uuid4(), _PAYLOAD, token)
    assert not await service.consume(interaction, account, wrong_payload, token)
    assert not await service.consume(interaction, account, _PAYLOAD, 'wrong-token')
    assert await service.consume(interaction, account, _PAYLOAD, token)


async def test_expiry_blocks_issue_and_consumption(
    proposal: tuple[DatabaseManager, FakeClock, UUID, UUID],
) -> None:
    database, clock, account, interaction = proposal
    service = ApprovalService(database, clock, GUIDManager())
    token = await service.issue(interaction, account, _PAYLOAD)
    assert token is not None
    clock.advance(timedelta(minutes=1))

    assert not await service.consume(interaction, account, _PAYLOAD, token)
    async with database.transaction() as session:
        stored = await session.get(InteractionRecord, interaction)
        assert stored is not None
        assert stored.status == 'resolved'
        assert stored.consumed_at is None
        approval = (
            await session.scalars(
                select(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.interaction_id == interaction,
                ),
            )
        ).one()
        assert approval.expires_at == clock.now()
        assert approval.consumed_at is None
        await session.delete(approval)
    assert await service.issue(interaction, account, _PAYLOAD) is None
