from collections.abc import AsyncIterator
from pathlib import Path
from typing import override
from uuid import UUID

import pytest
from pydantic import SecretStr

from app.contracts.runs import (
    BegunRun,
    DelegatedTurn,
    ExecutorSelection,
    RunClaim,
    RunnerUnavailableError,
)
from app.features.agents.config import SubagentDefinitionConfig, SubagentsConfig
from app.features.agents.entities import RoutingPolicy, SelectionPolicy
from app.features.agents.services import SubagentRunner
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    ModelRef,
    ProviderConfig,
    TextChunk,
    ToolCallChunk,
)
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.agents.test_turn_handler import (
    FakeDelegate,
    FakeModels,
    FakeSource,
    FakeStore,
    configured_handler,
    delegated_handler,
    request,
)
from tests.unit.app.features.subagents.test_subagents import source


class ProviderFailure(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f'provider failed: {status}')
        self.status_code = status


class FailingModel(FakeLLM):
    def __init__(self, status: int, chunks: tuple[CompletionChunk, ...] = ()) -> None:
        super().__init__([])
        self.status = status
        self.chunks = chunks

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        if request.model == 'first':
            for chunk in self.chunks:
                yield chunk
            raise ProviderFailure(self.status)
        yield TextChunk(text='fallback answer')
        yield FinishChunk(reason='stop')


@pytest.mark.parametrize('status', [429, 500, 503, 599])
async def test_api_chain_falls_through_before_output(status: int) -> None:
    llm = FailingModel(status)
    store = FakeStore()
    reply = RecordingReply()
    await configured_handler(llm, store, use=('openai/first', 'openai/second')).handle(
        request('hello'),
        reply,
    )
    assert [item.model for item in llm.requests] == ['first', 'second']
    assert reply.fragments == ['fallback answer']
    assert store.transcript.recorded == [(('hello',), 'fallback answer')]
    assert store.prepared[0][-1].model == 'first'
    assert store.outputs[-1].answering == {
        'provider': 'openai',
        'model': 'second',
        'executor': None,
    }


@pytest.mark.parametrize('status', [400, 401, 403, 404])
async def test_non_retryable_api_failure_is_final(status: int) -> None:
    llm = FailingModel(status)
    with pytest.raises(ProviderFailure):
        await configured_handler(
            llm,
            FakeStore(),
            use=('openai/first', 'openai/second'),
        ).handle(
            request('hello'),
            RecordingReply(),
        )
    assert len(llm.requests) == 1


@pytest.mark.parametrize(
    'chunks',
    [
        (TextChunk(text='started'),),
        (ToolCallChunk(index=0, id='call', name='echo', arguments='{}'),),
        (FinishChunk(reason='stop'),),
    ],
)
async def test_no_fallthrough_after_stream_started(
    chunks: tuple[CompletionChunk, ...],
) -> None:
    llm = FailingModel(503, chunks)
    with pytest.raises(ProviderFailure):
        await configured_handler(
            llm,
            FakeStore(),
            use=('openai/first', 'openai/second'),
        ).handle(
            request('hello'),
            RecordingReply(),
        )
    assert len(llm.requests) == 1


async def test_executor_groups_keep_order_and_models_across_api_entries() -> None:
    first = ExecutorSelection(executor='workstation/codex/main', model='fast')
    second = ExecutorSelection(executor='workstation/codex/main', model='slow')
    third = ExecutorSelection(executor='workstation/claude/main')
    delegate = FakeDelegate(RunnerUnavailableError('offline'))
    llm = FailingModel(429)
    reply = RecordingReply()
    handler = delegated_handler(
        FakeStore(),
        delegate,
        llm,
        use=('openai/first', first, second, 'openai/first', third, 'openai/last'),
        claim_timeout=17,
        turn_timeout=60,
        max_completion_tokens=123,
    )
    await handler.handle(request('hello'), reply)
    assert [call['executors'] for call in delegate.calls] == [(first, second), (third,)]
    assert all(call['claim_timeout_s'] == 17 for call in delegate.calls)
    assert all(call['timeout_s'] == 60 for call in delegate.calls)
    assert [item.model for item in llm.requests] == ['first', 'first', 'last']
    assert all(item.max_completion_tokens == 123 for item in llm.requests)
    assert reply.fragments[-1] == 'fallback answer'
    assert sum(item.code == 'runner_handover' for item in reply.notices) == 2


@pytest.mark.parametrize('answers', [True, False])
async def test_a_takeover_starts_at_the_group_of_the_begun_run(answers: bool) -> None:
    clock = FakeClock()
    runner = ExecutorSelection(executor='workstation/codex/main')
    delegate = FakeDelegate(
        DelegatedTurn(text='done') if answers else RunnerUnavailableError('limited'),
    )
    store, llm, reply = FakeStore(), FailingModel(429), RecordingReply()
    handler = delegated_handler(
        store,
        delegate,
        llm,
        use=('gone/first', runner, 'openai/last'),
    )
    taken_over = request('hello').model_copy(
        update={
            'policy': RoutingPolicy(selection=SelectionPolicy(fallback='other')),
            'claim': RunClaim(
                UUID(int=1),
                2,
                BegunRun(UUID(int=3), 'scout', (runner,), clock.now()),
            ),
        },
    )
    await handler.handle(taken_over, reply)
    assert reply.routed == ['scout']
    assert [call['executors'] for call in delegate.calls] == [()]
    if answers:
        assert (store.prepared, llm.requests, reply.notices) == ([], [], [])
        assert reply.fragments == ['done']
    else:
        assert len(store.prepared) == 1
        assert [item.model for item in llm.requests] == ['last']
        assert [item.code for item in reply.notices] == ['runner_handover']


@pytest.mark.parametrize('status', [429, 503])
async def test_busy_models_without_a_runner_ask_the_person_to_try_again(
    status: int,
) -> None:
    reply = RecordingReply()
    await configured_handler(
        FailingModel(status),
        FakeStore(),
        use=('openai/first',),
    ).handle(
        request('hello'),
        reply,
    )
    assert reply.fragments == []
    assert [item.code for item in reply.notices] == ['message_processing_failed']
    assert reply.finished


async def test_api_failure_can_fall_through_to_executors_without_a_notice() -> None:
    delegate = FakeDelegate(DelegatedTurn(text='remote answer'))
    reply = RecordingReply()
    await delegated_handler(
        FakeStore(),
        delegate,
        FailingModel(503),
        use=('openai/first', ExecutorSelection(executor='workstation/codex/main')),
    ).handle(request('hello'), reply)
    assert reply.fragments == ['remote answer']
    assert len(delegate.calls) == 1


async def test_provider_failure_after_a_tool_result_does_not_restart_the_turn() -> None:
    class AfterTool(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallChunk(
                    index=0,
                    id='call',
                    name='echo',
                    arguments='{"text":"tool result"}',
                )
                return
            raise ProviderFailure(503)

    llm = AfterTool([])
    with pytest.raises(ProviderFailure):
        await configured_handler(
            llm,
            FakeStore(),
            FakeSource('echo'),
            use=('openai/first', 'openai/second'),
        ).handle(request('hello'), RecordingReply())
    assert [item.model for item in llm.requests] == ['first', 'first']
    assert any(message.role == 'tool' for message in llm.requests[1].messages)


@pytest.mark.parametrize('child_model', [None, 'openai/child'])
async def test_cross_provider_fallback_keeps_subagents_on_the_agent_provider(
    tmp_path: Path,
    child_model: str | None,
) -> None:
    class FailOnce(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            if not self.requests:
                self.requests.append(request)
                raise ProviderFailure(429)
            async for chunk in super().stream(request):
                yield chunk

    class Providers(FakeModels):
        @override
        def provider_for(self, ref: ModelRef) -> ProviderConfig | None:
            return ProviderConfig(
                name=ref.provider or '',
                adapter='openai',
                api_key=SecretStr('test'),
                models=('first', 'child') if ref.provider == 'openai' else ('second',),
            )

    llm = FailOnce(
        [
            [
                ToolCallChunk(
                    index=0,
                    id='review',
                    name='agent',
                    arguments='{"name":"review","task":"review this"}',
                ),
            ],
            [TextChunk(text='child answer')],
            [TextChunk(text='parent answer')],
        ],
    )
    models = Providers(llm)
    store = FakeStore()
    handler = configured_handler(
        llm,
        store,
        source(tmp_path, SubagentRunner(models, FakeClock(), logger=make_logger())),
        use=('openai/first', 'other/second'),
        subagents=SubagentsConfig(
            definitions={
                'review': SubagentDefinitionConfig(
                    description='Review',
                    instructions='Review this',
                    model=child_model,
                ),
            },
        ),
    )
    handler.llm = models
    reply = RecordingReply()
    await handler.handle(request('hello'), reply)
    assert [item.model for item in llm.requests] == [
        'first',
        'second',
        'first' if child_model is None else 'child',
        'second',
    ]
    assert [ref.provider for ref in models.refs] == ['openai', 'other', 'openai']
    assert 'child answer' in str(llm.requests[-1].messages)
    assert reply.fragments == ['parent answer']
    assert store.prepared[0][-1] == ModelRef(provider='openai', model='first')


async def test_runner_and_api_fallback_both_receive_the_prepared_full_history() -> None:
    from app.features.agents.entities import TranscriptExecution
    from lib.llm import Message, TextSegment

    history = (
        Message(role='user', segments=(TextSegment(text='prepared full history'),)),
    )

    class PreparedStore(FakeStore):
        @override
        async def prepare(
            self,
            execution: TranscriptExecution,
            agent: str,
            ref: ModelRef,
            *,
            compact: bool = True,
        ) -> TranscriptExecution:
            await super().prepare(execution, agent, ref)
            return execution.model_copy(update={'history': history, 'summary_seq': 42})

    store = PreparedStore()
    delegate = FakeDelegate(RunnerUnavailableError('offline'))
    llm = FakeLLM([[TextChunk(text='API answer')]])
    await delegated_handler(
        store,
        delegate,
        llm,
        use=(ExecutorSelection(executor='workstation/codex/main'), 'openai/fallback'),
    ).handle(request('hello'), RecordingReply())
    assert len(store.prepared) == 1
    delegated_history = delegate.calls[0]['history']
    assert isinstance(delegated_history, str)
    assert 'prepared full history' in delegated_history
    assert delegate.calls[0]['summary_seq'] == 42
    assert llm.requests[0].messages[1].segments == history[0].segments


@pytest.mark.parametrize('delegated', [False, True])
async def test_input_span_interleaves_context_for_api_and_runner(
    delegated: bool,
) -> None:
    from app.features.agents.entities import TranscriptExecution
    from lib.llm import Message, TextSegment

    class InterleavedStore(FakeStore):
        @override
        async def prepare(
            self,
            execution: TranscriptExecution,
            agent: str,
            ref: ModelRef,
            *,
            compact: bool = True,
        ) -> TranscriptExecution:
            return execution.model_copy(
                update={
                    'input_order': (
                        0,
                        Message(
                            role='assistant',
                            segments=(TextSegment(text='interleaved push'),),
                        ),
                        Message(
                            role='assistant',
                            segments=(TextSegment(text='other output'),),
                        ),
                        1,
                    ),
                },
            )

    delegate = FakeDelegate(DelegatedTurn(text='runner answer'))
    llm = FakeLLM([[TextChunk(text='API answer')]])
    store = InterleavedStore()
    use = (
        (ExecutorSelection(executor='workstation/codex/main'), 'openai/model')
        if delegated
        else ('openai/model',)
    )
    await delegated_handler(store, delegate, llm, use=use).handle(
        request('old answer', 'new input'),
        RecordingReply(),
    )
    prompt = (
        str(delegate.calls[0]['prompt'])
        if delegated
        else '\n'.join(
            segment.text
            for message in llm.requests[0].messages
            for segment in message.segments
            if isinstance(segment, TextSegment)
        )
    )
    assert (
        prompt.index('old answer')
        < prompt.index('interleaved push')
        < prompt.index('other output')
        < prompt.index('new input')
    )


@pytest.mark.parametrize(
    'effort',
    [None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'],
)
async def test_agent_effort_applies_to_each_api_attempt(effort: str | None) -> None:
    llm = FailingModel(429)
    await configured_handler(
        llm,
        FakeStore(),
        use=('openai/first', 'openai/second'),
        effort=effort,
    ).handle(request('hello'), RecordingReply())
    assert [item.effort for item in llm.requests] == [effort] * 2


async def test_model_and_effort_only_apply_to_the_requested_turn() -> None:
    llm = FailingModel(503)
    store = FakeStore()
    handler = configured_handler(llm, store, use=('openai/default',), effort='high')
    selected = request('hello').model_copy(
        update={'model': 'openai/other', 'effort': 'none'},
    )
    plan = await handler.plan(selected)
    await handler.handle(plan.request, RecordingReply())
    await handler.handle(request('again'), RecordingReply())
    assert [(call.model, call.effort) for call in llm.requests] == [
        ('other', 'none'),
        ('default', 'high'),
    ]
    assert [entry[-1].model for entry in store.prepared] == ['other', 'default']


async def test_pinned_model_failure_never_triggers_a_fallback() -> None:
    llm = FailingModel(503)
    handler = configured_handler(llm, FakeStore(), use=('openai/second',))
    with pytest.raises(ProviderFailure):
        await handler.handle(
            request('hello').model_copy(update={'model': 'openai/first'}),
            RecordingReply(),
        )
    assert [call.model for call in llm.requests] == ['first']


async def test_effort_override_follows_fallback_without_changing_model_order() -> None:
    llm = FailingModel(503)
    store = FakeStore()
    handler = configured_handler(
        llm,
        store,
        use=('openai/first', 'openai/second'),
        effort='low',
    )
    await handler.handle(
        request('hello').model_copy(update={'effort': 'max'}),
        RecordingReply(),
    )
    assert [(call.model, call.effort) for call in llm.requests] == [
        ('first', 'max'),
        ('second', 'max'),
    ]
    assert store.outputs[-1].answering['effort'] == 'max'


async def test_explicit_model_can_answer_without_a_default_or_runner() -> None:
    delegate = FakeDelegate(RunnerUnavailableError('offline'))
    llm = FailingModel(503)
    handler = delegated_handler(FakeStore(), delegate, llm)
    await handler.handle(
        request('hello').model_copy(update={'model': 'openai/pinned'}),
        RecordingReply(),
    )
    assert [call.model for call in llm.requests] == ['pinned']
    assert not delegate.calls


async def test_concurrent_model_choices_survive_tool_calls() -> None:
    import asyncio

    barrier = asyncio.Barrier(2)

    class ConcurrentModel(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            self.requests.append(request)
            if any(message.role == 'tool' for message in request.messages):
                yield TextChunk(text='done')
                yield FinishChunk(reason='stop')
                return
            await asyncio.wait_for(barrier.wait(), timeout=5)
            yield ToolCallChunk(
                index=0,
                id='call',
                name='echo',
                arguments='{"text":"tool result"}',
            )

    llm = ConcurrentModel([])
    handler = configured_handler(
        llm,
        FakeStore(),
        FakeSource('echo'),
        use=('openai/default',),
    )
    choices = [('a', 'low'), ('b', 'high')]
    await asyncio.gather(
        *(
            handler.handle(
                request('hello').model_copy(
                    update={'model': f'openai/{name}', 'effort': level, 'chat': name},
                ),
                RecordingReply(),
            )
            for name, level in choices
        ),
    )
    assert sorted((call.model, call.effort) for call in llm.requests) == sorted(
        choices * 2,
    )
