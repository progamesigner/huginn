"""A committed runner result or card answer must survive the producer exiting."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ChannelCapabilities
from app.core.channels import topic_key
from app.features.channels.telegram.notifier import TelegramCapabilities
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.interactions.entities import (
    ActionProposal,
    InteractionSpec,
    ResponseInput,
)
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.runs.background import TurnWorker
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from app.features.tools.schedules.runner import ScheduledTurnRunner
from tests.helpers.clock import FakeClock
from tests.integration.app.features.runs.test_run_queue_pg import (
    _EXECUTORS,
    Harness,
    _crew_origin,
    _harness,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
def inline(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(TurnWorker, 'start', AsyncMock())
    monkeypatch.setattr(
        TelegramCapabilities,
        'capabilities',
        lambda _self, _channel: ChannelCapabilities(inline_buttons=True),
    )
    run = AsyncMock(return_value=True)
    monkeypatch.setattr(ScheduledTurnRunner, 'run', run, raising=False)
    return run


class ProducerExit(Exception):
    pass


async def _turns(session: AsyncSession, conversation: UUID) -> list[AgentRunRecord]:
    return list(
        await session.scalars(
            select(AgentRunRecord).where(
                AgentRunRecord.conversation_id == conversation,
                AgentRunRecord.kind == 'turn',
            ),
        ),
    )


def _interrupt(
    h: Harness,
    patch: pytest.MonkeyPatch,
    source: type[InteractionRecord | AgentRunRecord],
    identifier: UUID,
    conversation: UUID,
    *,
    rollback: bool,
) -> None:
    transaction = h.database.transaction
    producer = asyncio.current_task()

    @asynccontextmanager
    async def interrupted(alias: str | None = None) -> AsyncGenerator[AsyncSession]:
        async with transaction(alias) as session:
            yield session
            if asyncio.current_task() is not producer:
                return
            await session.flush()
            status = await session.scalar(
                select(source.status).where(source.id == identifier),
            )
            if status not in ('resolved', 'succeeded'):
                return
            if rollback:
                assert len(await _turns(session, conversation)) == 1
                raise ProducerExit
        # Simulate death before the caller can launch any in-process follow-up.
        raise ProducerExit

    patch.setattr(h.database, 'transaction', interrupted)


async def _queued(h: Harness, conversation: UUID, chat: UUID) -> UUID:
    async with h.database.session() as session:
        rows = await _turns(session, conversation)
        assert len(rows) == 1
        turn = rows[0]
        assert turn.topic_key == topic_key(chat, '17')
        assert turn.status == 'queued'
        assert turn.attempt_count == 0
        assert turn.runtime_kind == 'api'
        return turn.id


@pytest.mark.parametrize('rollback', [False, True], ids=['crash', 'rollback'])
async def test_runner_finish(
    database_url: str,
    inline: AsyncMock,
    rollback: bool,
) -> None:
    async with _harness(database_url) as h:
        origin, _ = await _crew_origin(h)
        executor = _EXECUTORS[50]
        run = await h.create(
            executor,
            origin=(origin.channel, origin.chat),
            origin_scope=origin.model_copy(update={'thread_key': '17'}),
            notify='finish',
        )
        assert run.conversation_id is not None
        assert run.chat_id is not None
        claim = (await h.claim(executor)).json()
        attempt = UUID(claim['attempt']['id'])

        async def report() -> None:
            await h.service.report(
                attempt,
                claim['token'],
                'succeeded',
                output={'count': 3},
            )

        with pytest.MonkeyPatch.context() as patch:
            _interrupt(
                h,
                patch,
                AgentRunRecord,
                run.id,
                run.conversation_id,
                rollback=rollback,
            )
            with pytest.raises(ProducerExit):
                await report()
        if rollback:
            assert (await h.state(run.id))[0] == 'running'
            async with h.database.session() as session:
                assert not await _turns(session, run.conversation_id)
            await report()
        assert (await h.state(run.id))[0] == 'succeeded'
        queued = await _queued(h, run.conversation_id, run.chat_id)
        attempt_id = str(attempt)
        assert (await h.renew(attempt_id, claim['token'])).status_code == 409
        replay = await h.report(
            attempt_id,
            claim['token'],
            status='succeeded',
            output={'count': 3},
        )
        assert replay.json() == {'attempt': 'succeeded', 'run': 'succeeded'}
        conflict = await h.report(attempt_id, claim['token'], status='failed')
        assert conflict.status_code == 409
        assert await _queued(h, run.conversation_id, run.chat_id) == queued
        async with h.database.session() as session:
            results = await session.scalars(
                select(EventRecord.id).where(
                    EventRecord.agent_run_id == run.id,
                    EventRecord.kind == 'run_result',
                ),
            )
            assert results.one() is not None
        assert all(call.args[2] != origin.chat for call in inline.call_args_list)


@pytest.mark.parametrize('rollback', [False, True], ids=['crash', 'rollback'])
@pytest.mark.parametrize('kind', ['question', 'approve', 'reject'])
async def test_card_answer(
    database_url: str,
    inline: AsyncMock,
    rollback: bool,
    kind: str,
) -> None:
    clock = FakeClock()
    async with _harness(database_url, clock=clock) as h:
        origin, account = await _crew_origin(h)
        question = kind == 'question'
        spec = (
            InteractionSpec(
                kind='ask_user',
                agent='crew',
                account=account,
                prompt='Title?',
            )
            if question
            else ActionProposal(
                agent='crew',
                account=account,
                prompt='Publish?',
                payload={'item': 3},
                tool_call=True,
            )
        )
        card, sent = await h.interactions.create(
            origin.channel,
            origin.chat,
            spec,
            thread_key='17',
        )
        assert sent
        assert card.conversation_id is not None
        assert card.chat_id is not None

        async def answer() -> bool:
            _, replayed = await h.interactions.resolve_once(
                card.id,
                account,
                ResponseInput(text='Draft')
                if question
                else ResponseInput(index=int(kind == 'reject')),
                channel=origin.channel,
                chat=origin.chat,
                via='api' if question else 'button',
            )
            return replayed

        with pytest.MonkeyPatch.context() as patch:
            _interrupt(
                h,
                patch,
                InteractionRecord,
                card.id,
                card.conversation_id,
                rollback=rollback,
            )
            with pytest.raises(ProducerExit):
                await answer()
        if rollback:
            assert (await h.interactions.get(card.id)).status == 'pending'
            async with h.database.session() as session:
                assert not await _turns(session, card.conversation_id)
            assert not await answer()
        assert (await h.interactions.get(card.id)).status == 'resolved'
        queued = await _queued(h, card.conversation_id, card.chat_id)
        assert await answer()
        clock.advance(timedelta(minutes=6))
        await h.interactions.sweep()
        clock.advance(timedelta(minutes=10))
        await h.interactions.sweep()
        assert (await h.interactions.get(card.id)).status == 'resolved'
        assert await _queued(h, card.conversation_id, card.chat_id) == queued
        assert all(call.args[2] != origin.chat for call in inline.call_args_list)


@pytest.mark.parametrize('minutes', [6, 16])
async def test_sweep_leaves_an_unspent_approval_for_the_worker(
    database_url: str,
    inline: AsyncMock,
    minutes: int,
) -> None:
    clock = FakeClock()
    async with _harness(database_url, clock=clock) as h:
        origin, account = await _crew_origin(h)
        card, sent = await h.interactions.create(
            origin.channel,
            origin.chat,
            ActionProposal(
                agent='crew',
                account=account,
                prompt='Publish?',
                payload={'item': 3},
                tool_call=True,
            ),
        )
        assert sent
        await h.interactions.resolve(
            card.id,
            account,
            ResponseInput(index=0),
            channel=origin.channel,
            chat=origin.chat,
            via='button',
        )
        clock.advance(timedelta(minutes=minutes))
        await h.interactions.sweep()
        assert (await h.interactions.get(card.id)).status == 'resolved'
        assert all(call.args[2] != origin.chat for call in inline.call_args_list)


@pytest.mark.parametrize('chat_turn', [False, True], ids=['script', 'push'])
async def test_silent_finish_and_answer_without_agent_do_not_start_turns(
    chat_turn: bool,
    database_url: str,
    inline: AsyncMock,
) -> None:
    async with _harness(database_url) as h:
        origin, account = await _crew_origin(h)
        executor = _EXECUTORS[51]
        run = await h.create(
            executor,
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
            notify='none',
        )
        claim = (await h.claim(executor)).json()
        await h.service.report(
            UUID(claim['attempt']['id']),
            claim['token'],
            'succeeded',
        )
        card, sent = await h.interactions.create(
            origin.channel,
            origin.chat,
            InteractionSpec(
                kind='ask_user',
                account=account,
                prompt='Title?',
                chat_turn=chat_turn,
            ),
        )
        assert sent
        assert card.conversation_id == run.conversation_id
        assert card.conversation_id is not None
        for replay in (False, True):
            _, replayed = await h.interactions.resolve_once(
                card.id,
                account,
                ResponseInput(text='Draft'),
                channel=origin.channel,
                chat=origin.chat,
            )
            assert replayed is replay
        async with h.database.session() as session:
            assert not await _turns(session, card.conversation_id)
            answers = await session.scalars(
                select(EventRecord).where(
                    EventRecord.interaction_id == card.id,
                    EventRecord.kind == 'answer',
                ),
            )
            assert answers.one().account_id == account
        assert all(call.args[2] != origin.chat for call in inline.call_args_list)


@pytest.mark.parametrize('failed', [True, False], ids=['notice', 'accepts'])
async def test_report_replay_preserves_notification_after_postcommit_error(
    database_url: str,
    inline: AsyncMock,
    failed: bool,
) -> None:
    async with _harness(database_url) as h:
        origin, _ = await _crew_origin(h)
        executor = _EXECUTORS[52]
        run = await h.create(
            executor,
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
            notify='failure' if failed else 'finish',
            max_attempts=1,
        )
        assert run.conversation_id is not None
        claim = (await h.claim(executor)).json()
        attempt = claim['attempt']['id']
        status = 'failed' if failed else 'succeeded'
        with pytest.MonkeyPatch.context() as patch:
            if failed:
                patch.setattr(
                    h.service,
                    '_notice',
                    AsyncMock(side_effect=RuntimeError('notice unavailable')),
                    raising=False,
                )
            else:
                patch.setattr(
                    ScheduledTurnRunner,
                    'accepts',
                    Mock(side_effect=RuntimeError('agent lookup unavailable')),
                    raising=False,
                )
            first = await h.report(attempt, claim['token'], status=status)
        assert first.json() == {'attempt': status, 'run': status}
        assert (await h.state(run.id))[0] == status
        replay = await h.report(attempt, claim['token'], status=status)
        assert replay.json() == first.json()
        async with h.database.session() as session:
            events = await session.scalars(
                select(EventRecord).where(
                    EventRecord.conversation_id == run.conversation_id,
                    EventRecord.agent_run_id == run.id,
                    EventRecord.kind == 'notice',
                ),
            )
            code = 'run_failed' if failed else 'run_finished'
            notices = [
                event
                for event in events
                if isinstance(event.body, dict)
                and event.body.get('code') == code
                and event.body.get('delivery')
            ]
            turns = await _turns(session, run.conversation_id)
            if failed:
                assert not turns
            assert len(notices) + len(turns) == 1
        assert all(call.args[2] != origin.chat for call in inline.call_args_list)


@pytest.mark.parametrize('agent', [True, False])
async def test_failed_file_send_preserves_the_turn_or_notice(
    database_url: str,
    inline: AsyncMock,
    agent: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.contracts.channels import ReplyArtifact

    async with _harness(database_url) as h:
        origin, _ = await _crew_origin(h)
        executor = _EXECUTORS[52]
        run = await h.create(
            executor,
            origin=(origin.channel, origin.chat),
            origin_scope=origin if agent else None,
            notify='finish',
        )
        assert run.conversation_id is not None
        claim = (await h.claim(executor)).json()
        file = ReplyArtifact(
            blob='sample',
            kind='document',
            mime='text/plain',
            data=b'a',
            size=1,
        )
        send = AsyncMock(side_effect=RuntimeError('offline'))
        monkeypatch.setattr(h.service, 'artifacts', AsyncMock(return_value=(file,)))
        monkeypatch.setattr(h.service, '_hand', send)
        for _ in range(2):
            await h.service.report(
                UUID(claim['attempt']['id']),
                claim['token'],
                'succeeded',
            )
        send.assert_awaited_once()
        async with h.database.session() as session:
            turns = await _turns(session, run.conversation_id)
            notices = await session.scalars(
                select(EventRecord).where(
                    EventRecord.agent_run_id == run.id,
                    EventRecord.kind == 'notice',
                ),
            )
            assert len(turns) == int(agent)
            assert len(notices.all()) == int(not agent)
