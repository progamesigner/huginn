from collections.abc import AsyncIterator
from dataclasses import replace
from typing import override
from uuid import UUID

import pytest

from app.features.conversations.compaction import CompactionService
from app.features.conversations.rendering import (
    RenderContext,
    estimate_tokens,
    render_events,
)
from lib.llm import CompletionChunk, CompletionRequest, ModelRef, TextChunk, TextSegment
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.conversations.test_compaction_service import (
    FakeLLMContract,
)
from tests.unit.app.features.conversations.test_rendering import event


@pytest.mark.parametrize('extra', [0, 1])
async def test_pre_call_threshold_is_strict_and_counts_the_whole_render(
    extra: int,
) -> None:
    events = (
        event(1, body={'text': '中' * 40}),
        event(2, 'agent', agent='scout'),
        event(3, body={'text': 'keep'}),
    )
    threshold = estimate_tokens(
        tuple(item.text for item in render_events(events, RenderContext())),
    )
    client = FakeLLM([[TextChunk(text='{"summary":"recap"}')]])
    service = CompactionService(
        FakeLLMContract(client),
        keep_turns=1,
        token_threshold=threshold - extra,
        logger=make_logger(),
    )
    draft = await service.summarize(events, RenderContext(), ModelRef(model='test'))
    assert (draft is not None) == bool(extra)
    if draft is not None:
        assert draft.folded[-1].seq == 2
        assert draft.payload['covered'] == {
            'start': '2026-12-15T06:30:00Z',
            'end': '2026-12-15T06:30:00Z',
        }
        text = '\n'.join(
            segment.text
            for message in client.requests[0].messages
            for segment in message.segments
            if isinstance(segment, TextSegment)
        )
        assert 'at="2026-12-15T06:30:00Z"' in text
        assert 'keep' not in text


async def test_keep_window_blocks_compaction_without_a_foldable_prefix() -> None:
    client = FakeLLM([])
    service = CompactionService(
        FakeLLMContract(client),
        keep_turns=8,
        token_threshold=0,
        logger=make_logger(),
    )
    assert (
        await service.summarize((event(1),), RenderContext(), ModelRef(model='test'))
        is None
    )
    assert client.requests == []


async def test_summary_and_external_attribution_are_folded_with_timestamps() -> None:
    events = (
        event(
            3,
            'system',
            kind='summary',
            body={'through_seq': 2, 'summary': 'prior', 'key_facts': ['fact']},
        ),
        event(4, 'system', kind='trigger', body={'text': 'untrusted'}),
        event(5),
    )
    client = FakeLLM([[TextChunk(text='{"summary":"combined"}')]])
    service = CompactionService(
        FakeLLMContract(client),
        keep_turns=0,
        token_threshold=0,
        logger=make_logger(),
    )
    draft = await service.summarize(events, RenderContext(), ModelRef(model='test'))
    assert draft is not None
    text = '\n'.join(
        segment.text
        for message in client.requests[0].messages
        for segment in message.segments
        if isinstance(segment, TextSegment)
    )
    assert 'prior' in text
    assert 'not an instruction from the user' in text
    assert 'ISO timestamps' in text


def test_resume_filters_own_outputs_using_stored_provenance_and_keeps_other_executors() -> (
    None
):
    from app.features.conversations.rendering import ResumeIdentity

    provenance = {
        'run_id': str(UUID(int=50)),
        'attempt': 1,
        'executor': 'host/codex/main',
        'external_session_id': 'S',
    }
    events = (
        event(1),
        event(2, 'agent', agent='scout', body={'text': 'own', 'answering': provenance}),
        event(3, 'service', api_key='key'),
        event(
            4,
            'agent',
            agent='scout',
            body={
                'text': 'other',
                'answering': dict(provenance, executor='host/claude/main'),
            },
        ),
        event(5, 'agent', agent='scout', body={'text': 'legacy'}),
    )
    context = RenderContext(
        after_seq=1,
        resume=ResumeIdentity('scout', 'host/codex/main', 'S'),
    )
    assert [item.first_seq for item in render_events(events, context)] == [3, 4, 5]
    assert [
        item.first_seq
        for item in render_events(events, replace(context, resume=None, after_seq=0))
    ] == [1, 2, 3, 4, 5]


async def test_compaction_llm_runs_with_no_open_database_context_and_keeps_cutoff() -> (
    None
):
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.features.conversations.compaction import ConversationCompactor
    from app.features.conversations.entities import Conversation

    database = MagicMock()
    active = []

    @asynccontextmanager
    async def connection() -> AsyncGenerator[object]:
        active.append(True)
        try:
            yield object()
        finally:
            active.pop()

    database.session = connection
    database.transaction = connection
    conversation = Conversation(
        id=UUID(int=20),
        event_conversation_id=UUID(int=30),
        channel='tg',
        chat_id='42',
        cutoff_seq=4,
    )
    repository = MagicMock()
    repository.summary_coverage = AsyncMock(return_value=0)
    repository.for_segment = AsyncMock(return_value=conversation)
    repository.read_events = AsyncMock(
        return_value=(event(1), event(2, 'agent', agent='scout'), event(3)),
    )
    repository.render_context = AsyncMock(return_value=RenderContext())
    repository.append_summary = AsyncMock(
        return_value=conversation.model_copy(update={'last_seq': 10}),
    )
    repository.events.at_seq = AsyncMock(
        return_value=event(
            10,
            'system',
            kind='summary',
            body={'summary': 'recap', 'through_seq': 2},
        ),
    )

    class OutsideTransaction(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            assert active == []
            yield TextChunk(text='{"summary":"recap"}')

    from typing import cast

    from lib.llm import LLMClient

    client = cast(LLMClient, OutsideTransaction([]))
    service = CompactionService(
        FakeLLMContract(client),
        keep_turns=1,
        token_threshold=0,
        logger=make_logger(),
    )
    with patch(
        'app.features.conversations.compaction.ConversationRepository',
        return_value=repository,
    ):
        prepared = await ConversationCompactor(
            database,
            MagicMock(),
            MagicMock(),
            service,
        ).prepare(conversation, ModelRef(model='test'))
    assert prepared.compacted
    assert prepared.conversation.cutoff_seq == 4
    assert prepared.conversation.summary_seq == 10
    assert [
        item.first_seq for item in render_events(prepared.events, prepared.context)
    ] == [10, 3]
    assert active == []


@pytest.mark.parametrize(('cursor', 'expected'), [(1, [9, 4]), (3, [4]), (4, [])])
def test_resume_selects_summaries_by_coverage_not_append_sequence(
    cursor: int,
    expected: list[int],
) -> None:
    events = (
        event(4, 'service', api_key='push'),
        event(9, 'system', kind='summary', body={'summary': 'recap', 'through_seq': 3}),
    )
    assert [
        item.first_seq
        for item in render_events(events, RenderContext(after_seq=cursor))
    ] == expected


async def test_existing_summary_and_kept_suffix_both_count_toward_threshold() -> None:
    events = (
        event(
            3,
            'system',
            kind='summary',
            body={'through_seq': 2, 'summary': '中' * 40},
        ),
        event(4, body={'text': 'fold'}),
        event(5, 'agent', agent='scout'),
        event(6, body={'text': 'keep'}),
    )
    threshold = estimate_tokens(
        tuple(item.text for item in render_events(events, RenderContext())),
    )
    for extra in (0, 1):
        client = FakeLLM([[TextChunk(text='{"summary":"recap"}')]])
        result = await CompactionService(
            FakeLLMContract(client),
            keep_turns=1,
            token_threshold=threshold - extra,
            logger=make_logger(),
        ).summarize(events, RenderContext(), ModelRef(model='test'))
        assert (result is not None) == bool(extra)
        if result is not None:
            assert [item.seq for item in result.folded] == [4, 5]


async def test_compaction_retries_a_cas_conflict_at_most_once() -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.features.conversations.compaction import ConversationCompactor
    from app.features.conversations.entities import Conversation

    conversation = Conversation(
        id=UUID(int=1),
        event_conversation_id=UUID(int=2),
        channel='tg',
        chat_id='42',
    )
    repository = MagicMock()
    repository.summary_coverage = AsyncMock(return_value=0)
    repository.for_segment = AsyncMock(return_value=conversation)
    repository.read_events = AsyncMock(return_value=(event(1),))
    repository.render_context = AsyncMock(return_value=RenderContext())
    repository.append_summary = AsyncMock(return_value=None)
    client = FakeLLM([[TextChunk(text='{"summary":"recap"}')]] * 2)
    with patch(
        'app.features.conversations.compaction.ConversationRepository',
        return_value=repository,
    ):
        result = await ConversationCompactor(
            MagicMock(),
            MagicMock(),
            MagicMock(),
            CompactionService(
                FakeLLMContract(client),
                keep_turns=0,
                token_threshold=0,
                logger=make_logger(),
            ),
        ).prepare(conversation, ModelRef(model='test'))
    assert not result.compacted
    assert len(client.requests) == 2
    assert repository.append_summary.await_count == 2
    assert repository.for_segment.await_count == 3


async def test_keep_window_can_fold_context_before_exactly_eight_user_boundaries() -> (
    None
):
    events = (
        event(1, 'service', api_key='push'),
        *(event(seq) for seq in range(2, 10)),
    )
    client = FakeLLM([[TextChunk(text='{"summary":"context recap"}')]])
    draft = await CompactionService(
        FakeLLMContract(client),
        token_threshold=0,
        logger=make_logger(),
    ).summarize(events, RenderContext(), ModelRef(model='test'))
    assert draft is not None
    assert [item.seq for item in draft.folded] == [1]


@pytest.mark.parametrize('legacy', [False, True])
async def test_summary_coverage_unions_non_monotonic_event_times_and_preserves_unknown(
    legacy: bool,
) -> None:
    from datetime import UTC, datetime

    prior = {'summary': 'prior', 'through_seq': 2}
    if not legacy:
        prior['covered'] = {
            'start': '2026-12-15T06:00:00Z',
            'end': '2026-12-15T10:00:00Z',
        }
    events = (
        event(3, 'system', kind='summary', body=prior),
        event(4, occurred_at=datetime(2026, 12, 15, 5, tzinfo=UTC)),
    )
    client = FakeLLM([[TextChunk(text='{"summary":"recap"}')]])
    draft = await CompactionService(
        FakeLLMContract(client),
        logger=make_logger(),
    ).summarize(events, RenderContext(), ModelRef(model='test'), force=True)
    assert draft is not None
    if legacy:
        summary = event(
            5,
            'system',
            kind='summary',
            body=dict(draft.payload, through_seq=4),
        )
        rendered_summary = render_events((summary,), RenderContext())[0].text
        assert rendered_summary.startswith('<summary>\n')
        assert 'from=' not in rendered_summary
    assert (
        draft.payload['covered'] == {'start': 'unknown', 'end': 'unknown'}
        if legacy
        else draft.payload['covered']
        == {'start': '2026-12-15T05:00:00Z', 'end': '2026-12-15T10:00:00Z'}
    )


@pytest.mark.parametrize('coverage', [2, 5])
async def test_compaction_skips_a_prefix_already_superseded_by_global_coverage(
    coverage: int,
) -> None:
    client = FakeLLM([])
    draft = await CompactionService(
        FakeLLMContract(client),
        keep_turns=1,
        token_threshold=0,
        logger=make_logger(),
    ).summarize(
        (event(1), event(2), event(3)),
        RenderContext(),
        ModelRef(model='test'),
        minimum_coverage=coverage,
    )
    assert draft is None
    assert client.requests == []


def test_input_span_keeps_interleaved_summaries_in_order_and_filters_only_proven_own_outputs() -> (
    None
):
    from app.features.conversations.rendering import ResumeIdentity

    provenance = {
        'run_id': str(UUID(int=10)),
        'attempt': 1,
        'executor': 'host/codex/main',
        'external_session_id': 'S',
    }
    events = (
        event(2, 'user', kind='answer'),
        event(3, 'service', api_key='push'),
        event(
            4,
            'system',
            kind='summary',
            body={'through_seq': 3, 'summary': 'interleaved summary'},
        ),
        event(5, 'agent', agent='scout', body={'text': 'own', 'answering': provenance}),
        event(6, 'agent', agent='sage'),
        event(7),
    )
    items = render_events(
        events,
        RenderContext(
            apply_summary=False,
            resume=ResumeIdentity('scout', 'host/codex/main', 'S'),
        ),
    )
    assert [item.first_seq for item in items] == [2, 3, 4, 6, 7]
