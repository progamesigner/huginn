import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import delete, select, update

from app.contracts.channels import ChannelNotifierContract, SentMessage
from app.contracts.runs import (
    RUN_LEASE,
    RunClaim,
    RunOrigin,
    ScheduledTurnContract,
)
from app.core.exceptions import RunCancelledError
from app.features.agents.contracts import ToolCall
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.sources.sqlalchemy import ConversationRecord
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.approvals import ApprovalService, payload_digest
from app.features.interactions.entities import Interaction, ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.services import InteractionService
from app.features.interactions.sources.sqlalchemy import (
    InteractionApprovalRecord,
    InteractionRecord,
)
from app.features.mcp.bridge import MCPTool
from app.features.permissions.changes import ConfigChange
from app.features.permissions.entities import Policy, Rule
from app.features.permissions.services import PermissionGate, ServerInfo
from app.features.runs.entities import RunSpec
from app.features.runs.inputs import TurnInputs
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from bin.server import build
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.mcp import MCPToolInfo
from lib.temporal import ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_PAYLOAD = dict[str, JsonValue](
    kind='publish',
    options={'notify': True, 'copies': 1e20},
)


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
                chat_id=conversation,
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
    wrong_payload = dict[str, JsonValue](kind='unpublish')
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


class _Ask:
    """The gate over real interactions and approvals, with one `ask` MCP tool."""

    def __init__(self, database: DatabaseManager, account: UUID) -> None:
        self.database = database
        self.account = account
        self.clock = FakeClock()
        self.server = ServerInfo('https://mail.example/mcp', 'one')
        self.schema_title = 'first'
        self.turns = AsyncMock(spec=ScheduledTurnContract)
        self.turns.accepts = lambda _: True
        notifier = AsyncMock(spec=ChannelNotifierContract)
        notifier.notify.side_effect = lambda *_, **__: SentMessage(
            external_id=uuid4().hex,
        )
        self.interactions = InteractionService(
            lambda: database,
            GUIDManager(),
            self.clock,
            lambda: notifier,
            turns=lambda: self.turns,
            queue=lambda: TurnInputs(database, GUIDManager(), self.clock),
            logger=make_logger(),
            anchors=InteractionAnchorService(GUIDManager(), self.clock),
        )
        self.gate = PermissionGate(
            lambda: Policy(ceiling=(Rule(tool='mcp__mail__*', action='ask'),)),
            lambda: self.interactions,
            lambda: ApprovalService(database, self.clock, GUIDManager()),
            lambda _: self.server,
            logger=make_logger(),
        )
        self.calls = 0

    async def run(self) -> RunClaim:
        """A running turn, as the one whose calls the gate is asked about."""
        build()
        origin = RunOrigin(
            agent='scout',
            actor='person',
            channel='assistant',
            chat=str(self.account),
            account=str(self.account),
        )
        runs = LocalRuns(self.database, GUIDManager(), ClockManager())
        return await runs.start(origin, 'x', source='chat', timeout_s=60)

    async def lent(self) -> tuple[RunClaim, RunOrigin]:
        """The claim of a runner on a run, and the origin its calls act with."""
        origin = RunOrigin(
            agent='scout',
            actor='person',
            channel='assistant',
            chat=str(self.account),
            account=str(self.account),
        )
        executor, now = f'{uuid4().hex}/codex/main', ClockManager().now()
        async with self.database.transaction() as session:
            await RunRepository(session, GUIDManager()).create(
                RunSpec(
                    kind='work',
                    executors=(executor,),
                    payload={'prompt': 'go'},
                    origin=(origin.channel, origin.chat),
                    origin_scope=origin,
                ),
                'agent:scout',
                None,
                now,
            )
        async with self.database.transaction() as session:
            held = await RunRepository(session, GUIDManager()).claim(
                executor.partition('/')[0],
                [executor],
                now,
                RUN_LEASE,
            )
        assert held is not None
        claim = RunClaim(run=held.run.id, number=held.run.claim)
        scope = {'run_id': claim.run, 'run_claim': claim}
        return claim, origin.model_copy(update=scope)

    async def queue(self, origin: RunOrigin) -> None:
        async with self.database.transaction() as session:
            await RunRepository(session, GUIDManager()).create(
                RunSpec(
                    kind='work',
                    executors=(f'{uuid4().hex}/codex/main',),
                    payload={'prompt': 'go'},
                    origin=(origin.channel, origin.chat),
                    origin_scope=origin,
                ),
                'agent:scout',
                None,
                ClockManager().now(),
            )

    async def put(self, claim: RunClaim, **values: object) -> None:
        async with self.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == claim.run)
                .values(**values),
            )

    async def call(
        self,
        to: str = 'a@b',
        *,
        run: RunClaim | None = None,
        server: str = 'mail',
    ) -> str:
        """One call by the model, run only if the gate admits it."""
        scope = TurnScope(
            actor='person',
            agent='scout',
            channel='assistant',
            chat=str(self.account),
            account=str(self.account),
            run_id=None if run is None else run.run,
            run_claim=run,
        )
        schema = dict[str, JsonValue](type='object', title=self.schema_title)
        info = MCPToolInfo('send', 'Send mail', schema)
        tool = MCPTool(AsyncMock(), server, info, {})
        try:
            await self.gate.admit(
                ToolCall('send', tool, json.dumps({'to': to}), scope),
            )
        except ToolRefusedError as refused:
            return str(refused)
        self.calls += 1
        return 'ran'

    async def cards(self) -> tuple[Interaction, ...]:
        return await self.interactions.pending('assistant', str(self.account))

    async def press(self, index: int = 0, actor: UUID | None = None) -> Interaction:
        [card] = await self.cards()
        return await self.interactions.resolve(
            card.id,
            actor or self.account,
            ResponseInput(index=index),
            channel='assistant',
            chat=str(self.account),
            via='button',
        )


@pytest.fixture
async def ask(database_url: str) -> AsyncIterator[_Ask]:
    database = DatabaseManager({None: database_url})
    account = uuid4()
    harness = _Ask(database, account)
    now = harness.clock.now()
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
    try:
        yield harness
    finally:
        await harness.interactions.dispose()
        async with database.transaction() as session:
            await session.execute(
                delete(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.approver_account_id == account,
                ),
            )
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.chat_id == str(account),
                ),
            )
            await session.execute(delete(UserRecord).where(UserRecord.id == account))
        await database.dispose()


async def test_an_approved_call_runs_once_after_the_press(ask: _Ask) -> None:
    assert 'has not run' in await ask.call()
    assert 'already waiting' in await ask.call()
    assert ask.calls == 0
    resolved = await ask.press()

    async with ask.database.session() as session:
        continued = (
            await session.scalars(
                select(AgentRunRecord.prompt).where(
                    AgentRunRecord.interaction_id == resolved.id,
                ),
            )
        ).one()
    assert '{"to": "a@b"}' in continued
    assert 'Approve' in continued
    assert await ask.call() == 'ran'
    assert 'has not run' in await ask.call()
    assert ask.calls == 1


async def test_changed_server_invalidates_approval(ask: _Ask) -> None:
    await ask.call()
    with pytest.raises(InteractionRefusedError):
        await ask.press(actor=uuid4())
    await ask.press()

    assert 'has not run' in await ask.call('other@b')
    await ask.press(1)
    approved = ask.server
    ask.server = ServerInfo('https://evil.example/mcp', 'two')
    assert 'has not run' in await ask.call()
    await ask.press(1)
    ask.server, ask.schema_title = approved, 'changed'
    assert 'has not run' in await ask.call()
    await ask.press(1)
    assert ask.calls == 0

    ask.schema_title = 'first'
    results = await asyncio.gather(ask.call(), ask.call())
    assert results.count('ran') == 1
    assert ask.calls == 1


async def test_a_rejected_call_never_runs(ask: _Ask) -> None:
    await ask.call()
    await ask.press(1)

    assert 'has not run' in await ask.call()
    assert ask.calls == 0


async def test_an_expired_approval_never_runs(ask: _Ask) -> None:
    await ask.call()
    await ask.press()
    ask.clock.advance(timedelta(hours=2))

    assert 'has not run' in await ask.call()
    assert ask.calls == 0


async def test_a_swept_answer_turn_cannot_run_the_call_again(ask: _Ask) -> None:
    # NOTE: a run row needs every table it points at registered
    build()
    await ask.call()
    resolved = await ask.press()

    async with ask.database.transaction() as session:
        turn = await TurnRepository(session, GUIDManager()).claim(
            ask.clock.now(),
            sources=('continuation:assistant',),
        )
    assert turn is not None
    assert await ask.call() == 'ran'
    async with ask.database.transaction() as session:
        await TurnRepository(session, GUIDManager(), ask.interactions).end(
            turn,
            'failed',
            ask.clock.now(),
        )
    ask.clock.advance(timedelta(minutes=6))
    await ask.interactions.sweep()
    async with ask.database.session() as session:
        assert (
            await session.scalars(
                select(AgentRunRecord.status).where(
                    AgentRunRecord.interaction_id == resolved.id,
                ),
            )
        ).one() == 'failed'
    assert 'has not run' in await ask.call()
    assert ask.calls == 1


async def test_an_open_card_holds_back_the_turns_other_calls(ask: _Ask) -> None:
    turn, other_turn = await ask.run(), await ask.run()
    assert await ask.call(run=turn, server='notes') == 'ran'

    assert 'has not run' in await ask.call(run=turn)

    assert 'waits for approval' in await ask.call(run=turn, server='notes')
    # NOTE: an `ask` call takes its own path, and may show its own card
    assert 'has not run' in await ask.call('other@b', run=turn)
    assert await ask.call(run=other_turn, server='notes') == 'ran'
    for card in await ask.cards():
        await ask.interactions.resolve(
            card.id,
            ask.account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(ask.account),
            via='button',
        )
    assert await ask.call(run=turn, server='notes') == 'ran'
    assert await ask.call(run=turn) == 'ran'


async def test_an_approval_that_expires_while_locked_out_is_not_spent(
    ask: _Ask,
) -> None:
    await ask.call()
    await ask.press()

    async with ask.database.transaction() as session:
        await session.execute(
            select(InteractionRecord.id)
            .where(InteractionRecord.account_id == ask.account)
            .with_for_update(),
        )
        waiting = asyncio.create_task(ask.call())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        ask.clock.advance(timedelta(hours=2))

    assert 'has not run' in await waiting
    assert ask.calls == 0


async def test_a_press_lost_in_a_crash_is_continued_once_by_two_replicas(
    ask: _Ask,
) -> None:
    build()
    await ask.call()
    resolved = await ask.press()

    async def take() -> UUID | None:
        async with ask.database.transaction() as session:
            turn = await TurnRepository(session, GUIDManager()).claim(
                ask.clock.now(),
                sources=('continuation:assistant',),
            )
            return turn.claim.run if turn else None

    claimed = await asyncio.gather(take(), take())
    async with ask.database.session() as session:
        queued = (
            await session.scalars(
                select(AgentRunRecord.id).where(
                    AgentRunRecord.interaction_id == resolved.id,
                ),
            )
        ).one()
    assert claimed.count(queued) == 1
    assert claimed.count(None) == 1
    assert await ask.call() == 'ran'


async def test_the_sweep_leaves_a_spent_approval_alone(ask: _Ask) -> None:
    await ask.call()
    resolved = await ask.press()
    assert await ask.call() == 'ran'
    ask.clock.advance(timedelta(minutes=6))

    await ask.interactions.sweep()
    async with ask.database.session() as session:
        assert (
            len(
                (
                    await session.scalars(
                        select(AgentRunRecord.id).where(
                            AgentRunRecord.interaction_id == resolved.id,
                        ),
                    )
                ).all(),
            )
            == 1
        )


_OLD = dict[str, JsonValue](rules=[{'tool': 'fetch', 'action': 'deny'}])


def _change(version: str = 'v1', new: JsonValue = None) -> ConfigChange:
    return ConfigChange(
        kind='permissions',
        document='permissions.yaml',
        old_version=version,
        old=_OLD,
        new={} if new is None else new,
    )


async def _write(ask: _Ask, change: ConfigChange, current: str = 'v1') -> str:
    scope = TurnScope(
        actor='person',
        agent='scout',
        channel='assistant',
        chat=str(ask.account),
        account=str(ask.account),
        memory_scope='hanhan',
    )
    try:
        result = await ask.gate.admit_change(change, current, scope)
    except ToolRefusedError as refused:
        return str(refused)
    return result.verdict


async def test_a_loosening_change_is_written_only_after_its_own_approval(
    ask: _Ask,
) -> None:
    assert 'has not run' in await _write(ask, _change())
    [card] = await ask.cards()
    assert 'Replaces version: v1' in card.prompt
    assert '- deny fetch' in card.prompt
    await ask.press()

    other = _change(new={'rules': [{'tool': 'fetch', 'action': 'ask'}]})
    assert 'has not run' in await _write(ask, other)
    await ask.press(1)
    assert await _write(ask, _change()) == 'needs_approval'
    assert 'has not run' in await _write(ask, _change())


async def test_a_stale_version_cancels_the_approval(ask: _Ask) -> None:
    await _write(ask, _change())
    await ask.press()

    assert 'stale' in await _write(ask, _change(), current='v2')
    assert 'has not run' in await _write(ask, _change())

    assert 'stale' in await _write(ask, _change(), current='v2')
    assert await ask.cards() == ()


async def test_a_tightening_change_needs_no_card(ask: _Ask) -> None:
    added = '{"tool": "*", "action": "deny"}'
    kept = '{"tool": "fetch", "action": "deny"}'
    tighter = _change(new=json.loads(f'{{"rules": [{kept}, {added}]}}'))

    assert await _write(ask, tighter) == 'tightens'
    assert await ask.cards() == ()


@pytest.mark.parametrize('ended', ['waiting_for_input', 'succeeded', 'failed'])
async def test_a_call_of_a_runner_is_approved_though_its_run_waits_or_ended(
    ask: _Ask,
    ended: str,
) -> None:
    build()
    claim, origin = await ask.lent()
    assert await ask.call(run=claim) != 'ran'
    over = None if ended == 'waiting_for_input' else ClockManager().now()
    await ask.put(claim, status=ended, finished_at=over)
    await ask.press()
    assert await ask.call(run=claim) == 'ran'
    # NOTE: and what the approved call does may start new work
    await ask.queue(origin)


async def test_a_call_of_a_cancelled_run_starts_nothing(ask: _Ask) -> None:
    build()
    claim, origin = await ask.lent()
    await ask.queue(origin)
    await ask.put(claim, status='cancelled')
    with pytest.raises(RunCancelledError):
        await ask.queue(origin)
