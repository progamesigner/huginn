from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from app.features.conversations.entities import Conversation
from app.features.conversations.rendering import RenderContext
from app.features.runs.repositories import RunRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from tests.unit.app.features.conversations.test_rendering import event


@pytest.mark.parametrize('pinned', [False, True])
async def test_reclaim_rebuilds_from_raw_input_without_nesting_rendered_prompts(
    pinned: bool,
) -> None:
    conversation = UUID(int=1)
    raw = (
        'Approved. Do not execute the action based on this message.'
        if pinned
        else 'work input'
    )
    run = AgentRunRecord(
        id=UUID(int=2),
        conversation_id=conversation,
        agent='scout',
        kind='work',
        resumes=False,
        session_mode='isolated',
        schedule_id=None,
        input_through_seq=1,
        prompt='work input',
        payload={
            'prompt': raw,
            'session': 'S',
            'session_through_seq': 1,
            'interaction_id': str(UUID(int=3)),
            'continuation_input': raw,
        }
        if pinned
        else {'prompt': raw},
    )
    repository = MagicMock()
    repository.for_segment = AsyncMock(
        return_value=Conversation(
            id=UUID(int=4),
            channel='tg',
            chat_id='42',
            event_conversation_id=conversation,
            last_seq=3,
        ),
    )
    repository.with_run_kinds = AsyncMock(side_effect=lambda events: tuple(events))
    repository.read_events = AsyncMock(
        return_value=(
            event(1, body={'text': 'history'}),
            event(2, 'service', api_key='push', body={'text': 'late push'}),
        ),
    )
    repository.render_context = AsyncMock(return_value=RenderContext())
    events = MagicMock()
    events.for_interaction = AsyncMock(
        return_value=event(3, 'user', kind='answer', body={'text': 'Approved.'}),
    )
    events.between = AsyncMock(return_value=())
    now = datetime(2026, 12, 16, tzinfo=UTC)
    with (
        patch(
            'app.features.runs.repositories.repository.ConversationRepository',
            return_value=repository,
        ),
        patch(
            'app.features.runs.repositories.repository.EventRepository',
            return_value=events,
        ),
    ):
        repo = RunRepository(MagicMock(), MagicMock())
        initial = await repo._resumed(
            run,
            ('host/codex/main',),
            'host/codex/main',
            now,
            pinned,
        )
        run.payload = initial
        repeated = await repo._resumed(
            run,
            ('host/codex/main',),
            'host/codex/main',
            now,
            pinned,
        )
    assert isinstance(initial, dict)
    assert isinstance(repeated, dict)
    assert repeated['prompt'] == initial['prompt']
    assert str(repeated['prompt']).count(raw) == 1


@pytest.mark.parametrize('waiting', [False, True])
async def test_legacy_report_never_infers_consumed_input_from_report_time_last_seq(
    waiting: bool,
) -> None:
    from app.features.runs.sources.sqlalchemy import AgentRunAttemptRecord

    now = datetime(2026, 12, 16, tzinfo=UTC)
    run = AgentRunRecord(
        id=UUID(int=1),
        conversation_id=UUID(int=2),
        agent='scout',
        kind='work' if waiting else 'turn',
        status='running',
        payload={},
        session_mode='shared',
        input_through_seq=None,
    )
    attempt = AgentRunAttemptRecord(
        id=UUID(int=3),
        status='running',
        executor='host/codex/main',
    )
    session = MagicMock()
    result = MagicMock()
    result.one_or_none.return_value = None
    session.execute = AsyncMock(return_value=result)
    session.scalar = AsyncMock(return_value=99)
    session.scalars = AsyncMock(return_value=())
    session.flush = AsyncMock()
    sessions = MagicMock()
    sessions.write = AsyncMock()
    events = MagicMock()
    events.append = AsyncMock()
    repo = RunRepository(session, MagicMock())
    repo._held = AsyncMock(return_value=(attempt, run))
    repo._input = AsyncMock(return_value=object() if waiting else None)
    repo._hydrate_one = AsyncMock()
    repo.wake = AsyncMock()
    with (
        patch(
            'app.features.runs.repositories.repository.EventRepository',
            return_value=events,
        ),
        patch(
            'app.features.runs.repositories.repository.EventSessionRepository',
            return_value=sessions,
        ),
    ):
        await repo.report(
            attempt.id,
            'token',
            'succeeded',
            now,
            output={'session': 'S'},
        )
    session.scalar.assert_not_awaited()
    sessions.write.assert_not_awaited()
    if waiting:
        assert isinstance(run.payload, dict)
        assert run.payload['session_through_seq'] == 0


@pytest.mark.parametrize('account_zone', [None, 'Asia/Tokyo', 'Invalid/Legacy'])
async def test_claim_time_prompt_uses_the_default_zone_without_an_account_override(
    account_zone: str | None,
) -> None:
    conversation = UUID(int=1)
    account = UUID(int=10)
    run = AgentRunRecord(
        id=UUID(int=2),
        conversation_id=conversation,
        agent='scout',
        kind='turn',
        resumes=False,
        session_mode='isolated',
        schedule_id=None,
        input_through_seq=1,
        payload={'first_seq': 1},
    )
    repository = MagicMock()
    repository.for_segment = AsyncMock(
        return_value=Conversation(
            id=UUID(int=4),
            channel='tg',
            chat_id='42',
            event_conversation_id=conversation,
            last_seq=1,
        ),
    )
    repository.with_run_kinds = AsyncMock(side_effect=lambda events: tuple(events))
    repository.read_events = AsyncMock(return_value=())
    repository.render_context = AsyncMock(
        return_value=RenderContext(
            time_zones={account: account_zone},
        ),
    )
    events = MagicMock()
    events.between = AsyncMock(
        return_value=(
            event(
                1,
                account_id=account,
                body={'text': 'hello'},
            ),
        ),
    )
    session = MagicMock()
    session.info = {'localization_defaults': lambda: ('en', 'Asia/Taipei')}
    with (
        patch(
            'app.features.runs.repositories.repository.ConversationRepository',
            return_value=repository,
        ),
        patch(
            'app.features.runs.repositories.repository.EventRepository',
            return_value=events,
        ),
    ):
        result = await RunRepository(session, MagicMock())._resumed(
            run,
            ('host/codex/main',),
            'host/codex/main',
            datetime(2026, 12, 16, tzinfo=UTC),
            False,
        )
    assert isinstance(result, dict)
    expected = 'Asia/Tokyo' if account_zone == 'Asia/Tokyo' else 'Asia/Taipei'
    assert expected in str(result['prompt'])
