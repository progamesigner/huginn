import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import override
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ReplyArtifact
from app.contracts.notices import Notice
from app.contracts.runs import (
    DelegatedTurn,
    DelegatedTurnError,
    ExecutorSelection,
    ExecutorTarget,
    Interruption,
    LocalOutcome,
    LocalRunsContract,
    RunClaim,
    RunFile,
    RunnerUnavailableError,
    RunOrigin,
    RunSteer,
    TurnDelegateContract,
)
from app.features.agents.config import (
    AgentConfig,
    DefaultsConfig,
)
from app.features.agents.contracts import (
    NamedTool,
    Tool,
    ToolHarvest,
    ToolSource,
    ToolSourceRegistry,
    TranscriptServiceContract,
    guided,
)
from app.features.agents.entities import (
    PromptAttachment,
    RoutingContext,
    RoutingPolicy,
    RoutingTurn,
    SelectionPolicy,
    TranscriptExecution,
    TranscriptOutput,
    TurnBudget,
    TurnPrompt,
    TurnRequest,
    TurnScope,
    resolve_budget,
)
from app.features.agents.exceptions import (
    MalformedToolCallError,
    TurnLostError,
    UnservableModelError,
)
from app.features.agents.router import Router
from app.features.agents.services import TurnHandler, _turn_scope
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    LLMClient,
    LLMContract,
    Message,
    ModelRef,
    ProviderConfig,
    TextChunk,
    TextSegment,
    ToolCallChunk,
    ToolCallSegment,
    ToolResultSegment,
)
from lib.temporal import ClockContract, ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply

from .test_agent_runner import (
    ARTIFACT,
    DrawTool,
    EchoTool,
    FakeLLM,
    SleepTool,
    StallingLLM,
    drawing,
)

DEFAULTS = DefaultsConfig(model='openai/default-model')


class FakeModels(LLMContract):
    client: LLMClient | None
    refs: list[ModelRef]

    def __init__(self, client: LLMClient | None) -> None:
        self.client = client
        self.refs = []

    @override
    def client_for(self, ref: ModelRef) -> LLMClient | None:
        self.refs.append(ref)
        return self.client

    @override
    def provider_for(self, ref: ModelRef) -> ProviderConfig | None:
        return None


class FakeTranscript:
    prior: tuple[Message, ...]
    recorded: list[tuple[tuple[str, ...], str]]

    def __init__(self, prior: tuple[Message, ...] = ()) -> None:
        self.prior = prior
        self.recorded = []


class FakeStore(TranscriptServiceContract):
    artifacts: list[ReplyArtifact]
    prepare_error: Exception | None
    prepared: list[tuple[str, str, str, ModelRef]]
    opened: list[tuple[str, str]]
    record_error: Exception | None
    transcript: FakeTranscript

    def __init__(
        self,
        transcript: FakeTranscript | None = None,
        *,
        prepare_error: Exception | None = None,
        record_error: Exception | None = None,
    ) -> None:
        self.artifacts = []
        self.notices = list[tuple[TurnRequest, Notice]]()
        self.outputs = list[TranscriptExecution]()
        self.targets = dict[UUID, tuple[str, str]]()
        self.prepare_error = prepare_error
        self.prepared = []
        self.compacted = list[bool]()
        self.opened = []
        self.record_error = record_error
        self.transcript = transcript or FakeTranscript()

    @override
    async def notice(self, request: TurnRequest, notice: Notice) -> None:
        self.notices.append((request, notice))

    @override
    async def start(
        self,
        request: TurnRequest,
        agent: str,
        *,
        origin: RunOrigin,
        timeout_s: int,
        runs: LocalRunsContract | None = None,
        session: AsyncSession | None = None,
        route: Callable[[RoutingContext], Awaitable[tuple[RunOrigin, int]]]
        | None = None,
    ) -> TranscriptExecution:
        if route is not None:
            turns, summary = (), None
            selection = request.policy.selection
            if (
                request.policy.agent is None
                and selection is not None
                and selection.history_limit
            ):
                turns, summary = await self.recent_turns(
                    request.channel,
                    request.chat,
                    selection.history_limit,
                )
            origin, timeout_s = await route(
                RoutingContext(current=request.prompts, turns=turns, summary=summary),
            )
        if not hasattr(self, 'inputs'):
            self.inputs = dict[UUID, tuple[TurnPrompt, ...]]()
        identifier = UUID(int=len(self.inputs) + 1)
        self.inputs[identifier] = request.prompts
        self.targets[identifier] = (request.channel, request.chat)
        claim = None
        if runs is not None:
            claim = await runs.start(
                origin,
                '\n\n'.join(prompt.text for prompt in request.prompts),
                source='chat',
                timeout_s=timeout_s,
            )
        history = await self.history(request.channel, request.chat)
        return TranscriptExecution(
            conversation_id=identifier,
            first_seq=1,
            claim=claim,
            history=history,
        )

    @override
    async def history(
        self,
        channel: str,
        chat: str,
    ) -> tuple[Message, ...]:
        self.opened.append((channel, chat))
        return self.transcript.prior

    @override
    async def document_blobs(self, channel: str, chat: str) -> frozenset[str]:
        return frozenset()

    @override
    async def output(
        self,
        execution: TranscriptExecution,
        agent: str,
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
        *,
        complete: bool = True,
    ) -> TranscriptOutput:
        self.outputs.append(execution)
        prompts = self.inputs[execution.conversation_id]
        if self.record_error is not None:
            raise self.record_error

        self.artifacts.extend(artifacts)
        self.transcript.recorded.append(
            (tuple(prompt.text for prompt in prompts), answer),
        )

        return TranscriptOutput()

    @override
    async def tool_events(
        self,
        execution: TranscriptExecution,
        agent: str,
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        pass

    @override
    async def prepare(
        self,
        execution: TranscriptExecution,
        agent: str,
        ref: ModelRef,
        *,
        compact: bool = True,
    ) -> TranscriptExecution:
        channel, chat = self.targets[execution.conversation_id]
        self.compacted.append(compact)
        self.prepared.append((channel, chat, agent, ref))
        if self.prepare_error is not None:
            raise self.prepare_error
        return execution


class SharedFakeStore(FakeStore):
    @override
    async def output(
        self,
        execution: TranscriptExecution,
        agent: str,
        answer: str,
        artifacts: Sequence[ReplyArtifact] = (),
        *,
        complete: bool = True,
    ) -> TranscriptOutput:
        prompts = self.inputs[execution.conversation_id]
        await super().output(execution, agent, answer, artifacts)
        replay = tuple(
            Message(role='user', segments=(TextSegment(text=prompt.text),))
            for prompt in prompts
            if prompt.text
        )
        if answer:
            replay = (
                *replay,
                Message(role='assistant', segments=(TextSegment(text=answer),)),
            )
        self.transcript.prior = (*self.transcript.prior, *replay)
        return TranscriptOutput()


def agents() -> dict[str, AgentConfig]:
    return {
        'scout': AgentConfig(
            description='scouts',
            instructions='be helpful',
            use=('openai/scout-model',),
        ),
    }


def answering(text: str = 'answer') -> FakeLLM:
    return FakeLLM([[TextChunk(text=text), FinishChunk(reason='stop')]])


class FakeSource(ToolSource):
    named: tuple[NamedTool, ...]
    unreachable: tuple[str, ...]

    def __init__(
        self,
        *names: str,
        tool: Tool | None = None,
        unreachable: tuple[str, ...] = (),
    ) -> None:
        self.named = tuple((name, tool or EchoTool()) for name in names)
        self.unreachable = unreachable

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        return ToolHarvest(tools=self.named, unreachable=self.unreachable)


def offered(llm: FakeLLM) -> list[str]:
    return [
        name
        for schema in llm.requests[0].tools
        if isinstance(schema, dict) and isinstance(function := schema['function'], dict)
        for name in [function['name']]
        if isinstance(name, str)
    ]


def _registry(source: ToolSource) -> ToolSourceRegistry:
    return ToolSourceRegistry(lambda: (source,))


def handler_with(llm: FakeLLM, source: ToolSource) -> TurnHandler:
    sources = _registry(source)

    return TurnHandler(
        llm=FakeModels(llm),
        router=Router(agents(), FakeModels(llm), DEFAULTS, logger=make_logger()),
        sources=sources,
        store=FakeStore(),
        clock=ClockManager(),
        logger=make_logger(),
    )


def make_handler(
    llm: FakeLLM | None,
    store: FakeStore,
    clock: ClockContract | None = None,
    *,
    default_max_completion_tokens: int | None = None,
) -> TurnHandler:
    return TurnHandler(
        llm=FakeModels(llm),
        router=Router(agents(), FakeModels(llm), DEFAULTS, logger=make_logger()),
        sources=ToolSourceRegistry(),
        store=store,
        clock=clock or ClockManager(),
        default_max_completion_tokens=default_max_completion_tokens,
        logger=make_logger(),
    )


def configured_handler(
    llm: FakeLLM | StallingLLM,
    store: FakeStore,
    source: ToolSource | None = None,
    **overrides: object,
) -> TurnHandler:
    agent = agents()['scout'].model_copy(update=overrides)
    sources = ToolSourceRegistry(lambda: () if source is None else (source,))

    return TurnHandler(
        llm=FakeModels(llm),
        router=Router(
            {'scout': agent},
            FakeModels(llm),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=sources,
        store=store,
        clock=ClockManager(),
        logger=make_logger(),
    )


def request(*texts: str) -> TurnRequest:
    return TurnRequest(
        channel='support_bot',
        chat='4242',
        policy=RoutingPolicy(agent='scout'),
        prompts=tuple(TurnPrompt(text=text, actor='user:1') for text in texts),
    )


def test_turn_scope_carries_the_last_prompts_identity() -> None:
    turn = request('hello')
    turn = turn.model_copy(
        update={
            'prompts': (
                TurnPrompt(
                    text='hello',
                    actor='user:1',
                    account='account-1',
                    handle='alice',
                ),
            ),
        },
    )

    assert _turn_scope(turn, 'scout', logger=make_logger()) == TurnScope(
        actor='user:1',
        agent='scout',
        channel='support_bot',
        chat='4242',
        account='account-1',
        handle='alice',
        participants=('account-1',),
    )


def test_turn_scope_withholds_identity_when_accounts_are_mixed() -> None:
    turn = request('first', 'second').model_copy(
        update={
            'prompts': (
                TurnPrompt(
                    text='first',
                    actor='user:1',
                    account='account-1',
                    handle='alice',
                ),
                TurnPrompt(
                    text='second',
                    message_id='77',
                    actor='user:2',
                    account='account-2',
                    handle='bob',
                ),
            ),
        },
    )

    scope = _turn_scope(turn, 'scout', logger=make_logger())

    assert scope.actor == 'user:2'
    assert scope.message_id == '77'
    assert scope.run_origin().message_id == '77'
    assert scope.account is None
    assert scope.handle is None


@pytest.mark.parametrize('linked_last', [True, False])
def test_turn_scope_withholds_identity_when_an_unlinked_actor_joins(
    linked_last: bool,
) -> None:
    linked = TurnPrompt(
        text='mine',
        actor='user:1',
        account='account-1',
        handle='alice',
    )
    unlinked = TurnPrompt(text='theirs', actor='user:2')
    prompts = (unlinked, linked) if linked_last else (linked, unlinked)
    turn = request('first', 'second').model_copy(update={'prompts': prompts})

    scope = _turn_scope(turn, 'scout', logger=make_logger())

    assert scope.account is None
    assert scope.handle is None


async def test_a_turn_streams_the_answer_and_finishes_the_reply() -> None:
    store = FakeStore()
    reply = RecordingReply()

    await make_handler(answering(), store).handle(request('hello'), reply)

    assert reply.fragments == ['answer']
    assert reply.finished
    assert not reply.abandoned


async def test_request_token_limit_overrides_agent_and_default() -> None:
    llm = answering()
    configured = agents()['scout'].model_copy(update={'max_completion_tokens': 8192})
    handler = TurnHandler(
        llm=FakeModels(llm),
        router=Router(
            {'scout': configured},
            FakeModels(llm),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        default_max_completion_tokens=16384,
        logger=make_logger(),
    )

    await handler.handle(
        request('hello').model_copy(update={'max_completion_tokens': 4096}),
        RecordingReply(),
    )

    assert llm.requests[0].max_completion_tokens == 4096


async def test_agent_token_limit_overrides_default() -> None:
    llm = answering()
    configured = agents()['scout'].model_copy(update={'max_completion_tokens': 8192})
    handler = TurnHandler(
        llm=FakeModels(llm),
        router=Router(
            {'scout': configured},
            FakeModels(llm),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        default_max_completion_tokens=16384,
        logger=make_logger(),
    )

    await handler.handle(request('hello'), RecordingReply())

    assert llm.requests[0].max_completion_tokens == 8192


async def test_default_token_limit_is_used_when_request_and_agent_omit_it() -> None:
    llm = answering()

    await make_handler(
        llm,
        FakeStore(),
        default_max_completion_tokens=16384,
    ).handle(request('hello'), RecordingReply())

    assert llm.requests[0].max_completion_tokens == 16384


async def test_omitted_token_limit_preserves_the_provider_default() -> None:
    llm = answering()

    await make_handler(llm, FakeStore()).handle(request('hello'), RecordingReply())

    assert llm.requests[0].max_completion_tokens is None


async def test_a_turn_tells_the_reply_which_agent_took_it() -> None:
    # NOTE: routing happens before the first token, so a client can name the agent it is
    # talking to while the answer is still streaming
    reply = RecordingReply()

    await make_handler(answering(), FakeStore()).handle(request('hello'), reply)

    assert reply.routed == ['scout']


async def test_a_turn_offers_the_model_every_tool_the_request_left_alone() -> None:
    llm = answering()

    await handler_with(llm, FakeSource('echo', 'recall')).handle(
        request('hello'),
        RecordingReply(),
    )

    assert offered(llm) == ['echo', 'recall']


# NOTE: silence here was the actively harmful part of an outage -- the agent answered as
# though it had consulted a memory server it never reached
async def test_a_turn_tells_the_model_which_servers_it_could_not_reach() -> None:
    llm = answering()

    await handler_with(
        llm,
        FakeSource('echo', unreachable=('muninn', 'skills')),
    ).handle(request('hello'), RecordingReply())

    instructions = llm.requests[0].messages[0]
    assert instructions.role == 'system'
    said = ' '.join(
        segment.text
        for segment in instructions.segments
        if isinstance(segment, TextSegment)
    )
    assert 'muninn, skills' in said
    assert 'be helpful' in said


async def test_a_turn_with_every_server_reachable_says_nothing_extra() -> None:
    llm = answering()

    await handler_with(llm, FakeSource('echo')).handle(
        request('hello'),
        RecordingReply(),
    )

    instructions = llm.requests[0].messages[0]
    texts = [
        segment.text
        for segment in instructions.segments
        if isinstance(segment, TextSegment)
    ]
    assert len(texts) == 1
    assert texts[0].startswith('be helpful')
    assert 'Unavailable for this turn' not in texts[0]


async def test_a_turn_never_offers_the_model_a_denied_tool() -> None:
    # NOTE: the api key that opened the turn may take a tool away from the agent, and
    # the only place that can be observed is what the model was offered
    llm = answering()

    await handler_with(llm, FakeSource('echo', 'recall')).handle(
        request('hello').model_copy(update={'denied_tools': frozenset({'recall'})}),
        RecordingReply(),
    )

    assert offered(llm) == ['echo']


async def test_a_turn_opens_the_transcript_of_the_agent_it_routed_to() -> None:
    store = FakeStore()

    await make_handler(answering(), store).handle(request('hello'), RecordingReply())

    assert store.opened == [('support_bot', '4242')]


async def test_a_turn_records_its_prompts_and_answer() -> None:
    store = FakeStore()

    await make_handler(answering(), store).handle(
        request('first', 'second'),
        RecordingReply(),
    )

    assert store.transcript.recorded == [(('first', 'second'), 'answer')]


async def test_a_turn_replays_the_stored_history_into_the_model() -> None:
    prior = (Message(role='user', segments=(TextSegment(text='earlier'),)),)
    store = FakeStore(FakeTranscript(prior))
    llm = answering()

    await make_handler(llm, store).handle(request('hello'), RecordingReply())

    sent = llm.requests[0].messages
    # NOTE: system instructions, then the stored history, then this round's prompts
    assert [message.role for message in sent] == ['system', 'user', 'user']
    assert sent[1] is prior[0]


async def test_a_chat_replays_history_after_routing_to_a_different_agent() -> None:
    store = SharedFakeStore()
    llm = FakeLLM(
        [
            [TextChunk(text='one'), FinishChunk(reason='stop')],
            [TextChunk(text='two'), FinishChunk(reason='stop')],
        ],
    )
    configs = {
        'quick': AgentConfig(description='quick', instructions='answer briefly'),
        'deep': AgentConfig(description='deep', instructions='answer fully'),
    }
    models = FakeModels(llm)
    handler = TurnHandler(
        llm=models,
        router=Router(configs, models, DEFAULTS, logger=make_logger()),
        sources=ToolSourceRegistry(),
        store=store,
        clock=ClockManager(),
        defaults=DEFAULTS,
        logger=make_logger(),
    )

    await handler.handle(
        request('first').model_copy(update={'policy': RoutingPolicy(agent='quick')}),
        RecordingReply(),
    )
    await handler.handle(
        request('second').model_copy(update={'policy': RoutingPolicy(agent='deep')}),
        RecordingReply(),
    )

    second = llm.requests[1].messages
    assert [message.role for message in second] == [
        'system',
        'user',
        'assistant',
        'user',
    ]
    assert isinstance(second[1].segments[0], TextSegment)
    assert second[1].segments[0].text == 'first'


async def test_every_prompt_of_a_coalesced_round_reaches_the_model() -> None:
    llm = answering()

    await make_handler(llm, FakeStore()).handle(
        request('first', 'second'),
        RecordingReply(),
    )

    texts = [
        segment.text
        for message in llm.requests[0].messages
        if message.role == 'user'
        # NOTE: segments[0] is the current-time stamp every user message carries
        for segment in message.segments[1:]
        if isinstance(segment, TextSegment) and not segment.text.startswith('\nnow ')
    ]
    assert texts == ['first', 'second']


async def test_compaction_is_prepared_before_the_model_call() -> None:
    store = FakeStore()

    class CheckPreparation(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            assert len(store.prepared) == 1
            yield TextChunk(text='done')

    await make_handler(CheckPreparation([]), store).handle(
        request('hello'),
        RecordingReply(),
    )

    assert store.prepared == [
        (
            'support_bot',
            '4242',
            'scout',
            ModelRef(model='scout-model', provider='openai'),
        ),
    ]


async def test_a_turn_asks_the_provider_the_agent_pinned() -> None:
    llm = answering()
    models = FakeModels(llm)
    pinned = agents()['scout'].model_copy(
        update={'use': ('bifrost/scout-model',)},
    )
    handler = TurnHandler(
        llm=models,
        router=Router(
            {'scout': pinned},
            FakeModels(llm),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        logger=make_logger(),
    )

    await handler.handle(request('hello'), RecordingReply())

    assert models.refs == [ModelRef(model='scout-model', provider='bifrost')]


async def test_an_agent_without_a_model_inherits_the_default_provider() -> None:
    llm = answering()
    models = FakeModels(llm)
    bare = AgentConfig(description='scouts', instructions='be helpful')
    defaults = DefaultsConfig(model='openai/default-model')
    handler = TurnHandler(
        llm=models,
        router=Router({'scout': bare}, FakeModels(llm), defaults, logger=make_logger()),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        defaults=defaults,
        logger=make_logger(),
    )

    await handler.handle(request('hello'), RecordingReply())

    assert models.refs == [ModelRef(model='default-model', provider='openai')]


async def test_an_agent_model_includes_its_own_provider() -> None:
    llm = answering()
    models = FakeModels(llm)
    defaults = DefaultsConfig(model='openai/default-model')
    handler = TurnHandler(
        llm=models,
        router=Router(agents(), FakeModels(llm), defaults, logger=make_logger()),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        defaults=defaults,
        logger=make_logger(),
    )

    await handler.handle(request('hello'), RecordingReply())

    assert models.refs == [ModelRef(model='scout-model', provider='openai')]


# NOTE: the live failure -- tool assembly or the stream raised, nothing was recorded, and
# the next turn could not tell the round had ever happened
async def test_a_turn_that_raises_still_records_what_it_had_said() -> None:
    store = FakeStore()
    reply = RecordingReply()
    llm = FakeLLM(
        [
            [
                TextChunk(text='let me look'),
                ToolCallChunk(index=0, arguments='{}'),
                FinishChunk(reason='tool_calls'),
            ],
        ],
    )

    with pytest.raises(MalformedToolCallError):
        await make_handler(llm, store).handle(request('hello'), reply)

    assert store.transcript.recorded == [(('hello',), 'let me look')]
    assert not reply.finished


async def test_a_turn_that_raises_before_answering_records_the_prompt_alone() -> None:
    store = FakeStore()

    with pytest.raises(MalformedToolCallError):
        await make_handler(
            FakeLLM([[ToolCallChunk(index=0, arguments='{}')]]),
            store,
        ).handle(request('hello'), RecordingReply())

    assert store.transcript.recorded == [(('hello',), '')]


class BrokenSource(ToolSource):
    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        raise RuntimeError('the tool server is unreachable')


# NOTE: this is where the live MCP failure landed -- assembling the tool set threw before
# the model was ever asked, and the round left no trace at all
async def test_a_turn_that_cannot_assemble_its_tools_still_records_the_prompt() -> None:
    store = FakeStore()
    handler = TurnHandler(
        llm=FakeModels(answering()),
        router=Router(
            agents(),
            FakeModels(answering()),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=_registry(BrokenSource()),
        store=store,
        clock=ClockManager(),
        logger=make_logger(),
    )

    with pytest.raises(RuntimeError, match='unreachable'):
        await handler.handle(request('hello'), RecordingReply())

    assert store.transcript.recorded == [(('hello',), '')]


async def test_a_failing_salvage_does_not_replace_the_turns_own_failure() -> None:
    store = FakeStore(record_error=RuntimeError('the database is down'))

    with pytest.raises(MalformedToolCallError):
        await make_handler(
            FakeLLM([[ToolCallChunk(index=0, arguments='{}')]]),
            store,
        ).handle(request('hello'), RecordingReply())


# NOTE: the handler names the ending and the channel words it -- so what is asserted here
# is the signal, and how it reads is TelegramReply's business
async def test_a_timed_out_turn_tells_the_reply_it_ran_out_of_time() -> None:
    reply = RecordingReply()
    store = FakeStore()

    await configured_handler(
        StallingLLM('half an '),
        store,
        turn_timeout=0.05,
    ).handle(request('hello'), reply)

    assert reply.endings == ['timeout']
    assert reply.finished
    # NOTE: the ending is for the reader, never folded into the model's own words
    assert store.transcript.recorded == [(('hello',), 'half an ')]


async def test_a_turn_out_of_iterations_tells_the_reply_it_ran_out_of_steps() -> None:
    def calling() -> list[CompletionChunk]:
        return [
            ToolCallChunk(index=0, id='call_1', name='echo', arguments='{"text": "a"}'),
            FinishChunk(reason='tool_calls'),
        ]

    reply = RecordingReply()

    await configured_handler(
        FakeLLM([calling()]),
        FakeStore(),
        FakeSource('echo'),
        max_iterations=1,
    ).handle(request('hello'), reply)

    assert reply.endings == ['exhausted']
    assert reply.finished


async def test_a_completed_turn_names_no_ending_at_all() -> None:
    reply = RecordingReply()

    await make_handler(answering(), FakeStore()).handle(request('hello'), reply)

    assert reply.endings == []
    assert reply.fragments == ['answer']


async def test_a_failed_compaction_does_not_fail_a_delivered_answer() -> None:
    store = FakeStore(prepare_error=RuntimeError('summariser died'))
    reply = RecordingReply()

    await make_handler(answering(), store).handle(request('hello'), reply)

    assert reply.finished


# NOTE: the live failure this guards against -- the budget expired mid-answer, the runner
# raised, and the rollback took the round's prompts and answer out of the transcript with
# it, so the next turn had no idea the conversation had happened
async def test_an_expired_turn_still_records_what_it_managed_to_say() -> None:
    store = FakeStore()
    reply = RecordingReply()

    await configured_handler(
        StallingLLM('half an '),
        store,
        turn_timeout=0.05,
    ).handle(request('hello'), reply)

    assert store.transcript.recorded == [(('hello',), 'half an ')]
    assert reply.finished
    assert not reply.abandoned


async def test_the_agents_iteration_cap_reaches_the_runner() -> None:
    def calling() -> list[CompletionChunk]:
        return [
            ToolCallChunk(index=0, id='call_1', name='echo', arguments='{"text": "a"}'),
            FinishChunk(reason='tool_calls'),
        ]

    llm = FakeLLM([calling(), calling()])

    await configured_handler(
        llm,
        FakeStore(),
        FakeSource('echo'),
        max_iterations=1,
    ).handle(request('hello'), RecordingReply())

    assert len(llm.requests) == 1


async def test_the_agents_tool_timeout_reaches_the_runner() -> None:
    llm = FakeLLM(
        [
            [
                ToolCallChunk(
                    index=0,
                    id='call_1',
                    name='sleep',
                    arguments='{"seconds": 5.0}',
                ),
                FinishChunk(reason='tool_calls'),
            ],
            [TextChunk(text='answer'), FinishChunk(reason='stop')],
        ],
    )
    reply = RecordingReply()

    await configured_handler(
        llm,
        FakeStore(),
        FakeSource('sleep', tool=SleepTool()),
        tool_timeout=0.05,
    ).handle(request('hello'), reply)

    assert reply.tools == [('sleep', 'started'), ('sleep', 'failed')]


async def test_an_agent_that_configures_nothing_keeps_the_built_in_budget() -> None:
    assert resolve_budget(agents()['scout'], DEFAULTS) == TurnBudget()


async def test_an_agent_budget_overrides_only_what_it_sets() -> None:
    agent = agents()['scout'].model_copy(update={'turn_timeout': 900.0})

    budget = resolve_budget(agent, DEFAULTS)

    assert budget.turn_timeout == 900.0
    assert budget.max_iterations == TurnBudget().max_iterations
    assert budget.tool_timeout == TurnBudget().tool_timeout


async def test_the_defaults_budget_backs_an_agent_that_sets_none() -> None:
    defaults = DEFAULTS.model_copy(update={'max_iterations': 30, 'turn_timeout': 600.0})

    budget = resolve_budget(agents()['scout'], defaults)

    assert budget.max_iterations == 30
    assert budget.turn_timeout == 600.0
    assert budget.tool_timeout == TurnBudget().tool_timeout


async def test_an_agent_budget_overrides_the_defaults_budget() -> None:
    defaults = DEFAULTS.model_copy(update={'max_iterations': 30, 'turn_timeout': 600.0})
    agent = agents()['scout'].model_copy(update={'max_iterations': 5})

    budget = resolve_budget(agent, defaults)

    assert budget.max_iterations == 5
    assert budget.turn_timeout == 600.0


async def test_a_model_without_a_provider_refuses_the_turn() -> None:
    store = FakeStore()

    with pytest.raises(UnservableModelError):
        await make_handler(None, store).handle(request('hello'), RecordingReply())

    assert store.opened == []


async def test_a_round_with_nothing_to_answer_is_not_a_turn() -> None:
    store = FakeStore()

    await make_handler(answering(), store).handle(request(), RecordingReply())

    assert store.opened == []
    assert store.prepared == []


async def test_every_user_message_of_the_round_carries_the_same_header() -> None:
    now = datetime(2026, 3, 4, 12, 30, tzinfo=UTC)
    llm = answering()

    await make_handler(llm, FakeStore(), FakeClock(now)).handle(
        request('first', 'second'),
        RecordingReply(),
    )

    headers = [
        segment.text
        for message in llm.requests[0].messages
        if message.role == 'user'
        for segment in message.segments[:1]
        if isinstance(segment, TextSegment)
    ]
    assert headers == [
        '<message at="2026-03-04T12:30:00Z"/>\n',
        '<message at="2026-03-04T12:30:00Z" day="Wed" tz="UTC"/>\n',
    ]


@pytest.mark.parametrize(
    ('fixed', 'limit', 'expected_calls'),
    [(True, 6, 0), (False, 0, 0), (False, 2, 1)],
)
async def test_routing_context_loads_history_only_when_needed(
    fixed: bool,
    limit: int,
    expected_calls: int,
) -> None:
    store = FakeStore()
    store.recent_turns = AsyncMock(
        return_value=(
            (RoutingTurn(agent='a', user=('before',), answer='answer'),),
            'summary',
        ),
    )
    router = Router({}, FakeModels(None), logger=make_logger())
    router.resolve = AsyncMock(side_effect=RuntimeError('stop after routing'))
    handler = TurnHandler(
        FakeModels(None),
        router,
        ToolSourceRegistry(),
        store,
        ClockManager(),
        logger=make_logger(),
    )
    prompts = (TurnPrompt(text='one', actor='u'), TurnPrompt(text='two', actor='u'))
    request = TurnRequest(
        channel='test',
        chat='chat',
        policy=RoutingPolicy(
            agent='a' if fixed else None,
            selection=SelectionPolicy(fallback='a', history_turns=limit),
        ),
        prompts=prompts,
    )
    with pytest.raises(RuntimeError, match='stop after routing'):
        await handler.handle(request, RecordingReply())
    assert store.recent_turns.await_count == expected_calls
    context = router.resolve.call_args.args[2]
    assert isinstance(context, RoutingContext)
    assert context.current == prompts
    assert bool(context.turns) == bool(expected_calls)


async def test_a_turn_records_the_artifacts_its_tools_produced() -> None:
    store = FakeStore()
    reply = RecordingReply()

    await configured_handler(
        drawing(),
        store,
        FakeSource('draw', tool=DrawTool()),
    ).handle(request('draw me a chart'), reply)

    assert reply.artifacts == [ARTIFACT]
    assert store.artifacts == [ARTIFACT]
    assert store.transcript.recorded == [(('draw me a chart',), 'here it is')]


async def test_a_dependency_timeout_is_a_failure_not_the_turn_deadline() -> None:
    class Stalled(ToolSource):
        @override
        async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
            raise TimeoutError('memory service timed out')

    reply = RecordingReply()
    handler = configured_handler(FakeLLM([]), FakeStore(), Stalled())
    with pytest.raises(TimeoutError):
        await handler.handle(request('hello'), reply)
    assert 'timeout' not in reply.endings


class FakeDelegate(TurnDelegateContract):
    calls: list[dict[str, object]]
    answer: DelegatedTurn | DelegatedTurnError | RunnerUnavailableError

    def __init__(
        self,
        answer: DelegatedTurn | DelegatedTurnError | RunnerUnavailableError,
    ) -> None:
        self.calls = []
        self.answer = answer

    @override
    async def run(
        self,
        origin: RunOrigin,
        executors: Sequence[ExecutorTarget],
        prompt: str,
        *,
        instructions: str | None,
        history: str = '',
        first_seq: int | None = None,
        summary_seq: int | None = None,
        resume: bool,
        timeout_s: int,
        claim_timeout_s: int,
        files: Sequence[RunFile] = (),
        guidance: Callable[[], Awaitable[Sequence[RunSteer]]] | None = None,
        on_run: Callable[[UUID], Awaitable[None]] | None = None,
        isolated: bool = False,
        group: bool = False,
    ) -> DelegatedTurn:
        self.calls.append(
            {
                'origin': origin,
                'executors': tuple(executors),
                'claim_timeout_s': claim_timeout_s,
                'prompt': prompt,
                'instructions': instructions,
                'history': history,
                'first_seq': first_seq,
                'summary_seq': summary_seq,
                'resume': resume,
                'timeout_s': timeout_s,
                'files': tuple(files),
                'steers': () if guidance is None else tuple(await guidance()),
            },
        )
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def delegated_handler(
    store: FakeStore,
    delegate: FakeDelegate,
    llm: FakeLLM | None = None,
    **overrides: object,
) -> TurnHandler:
    use = (
        ExecutorSelection(executor='workstation/codex/main'),
        ExecutorSelection(executor='workstation/claude/main'),
    )
    agent = agents()['scout'].model_copy(
        update={'use': use, 'turn_timeout': 60, **overrides},
    )
    return TurnHandler(
        llm=FakeModels(llm),
        router=Router(
            {'scout': agent},
            FakeModels(llm),
            DEFAULTS,
            logger=make_logger(),
        ),
        sources=ToolSourceRegistry(),
        store=store,
        clock=ClockManager(),
        logger=make_logger(),
        delegate=delegate,
    )


async def test_a_runner_runtime_agent_answers_through_its_executor() -> None:
    store = FakeStore()
    reply = RecordingReply()
    delegate = FakeDelegate(DelegatedTurn(text='done remotely'))

    await delegated_handler(store, delegate).handle(request('fix it', 'now'), reply)

    assert delegate.calls == [
        {
            'origin': RunOrigin(
                conversation_id=UUID(int=1),
                agent='scout',
                actor='user:1',
                channel='support_bot',
                chat='4242',
            ),
            'executors': (
                ExecutorSelection(executor='workstation/codex/main'),
                ExecutorSelection(executor='workstation/claude/main'),
            ),
            'claim_timeout_s': 45,
            'prompt': delegate.calls[0]['prompt'],
            'history': '',
            'first_seq': 1,
            'summary_seq': None,
            'instructions': delegate.calls[0]['instructions'],
            'resume': False,
            'timeout_s': 60,
            'files': (),
            'steers': (),
        },
    ]
    assert str(delegate.calls[0]['instructions']).startswith('be helpful')
    assert '/>\nfix it' in str(delegate.calls[0]['prompt'])
    assert 'tz="UTC"/>\nnow' in str(delegate.calls[0]['prompt'])
    assert reply.routed == ['scout']
    assert reply.fragments == ['done remotely']
    assert reply.finished
    assert store.transcript.recorded == [(('fix it', 'now'), 'done remotely')]
    assert store.prepared == []


async def test_a_runner_runtime_agent_hands_the_chats_files_to_the_run() -> None:
    delegate = FakeDelegate(DelegatedTurn(text='read it'))
    photo = PromptAttachment(
        kind='image',
        mime='image/png',
        reference='r1',
        unique='u1',
        data=b'png',
        hint='[image]',
        name='shot.png',
    )
    turn = request('look')
    turn = turn.model_copy(
        update={
            'prompts': (turn.prompts[0].model_copy(update={'attachments': (photo,)}),),
        },
    )

    await delegated_handler(FakeStore(), delegate).handle(turn, RecordingReply())

    assert delegate.calls[0]['files'] == (
        RunFile(mime='image/png', data=b'png', name='shot.png'),
    )
    assert 'tz="UTC"/>\nlook\n[image]' in str(delegate.calls[0]['prompt'])


async def test_a_runner_runtime_agent_resumes_once_the_chat_has_history() -> None:
    prior = (Message(role='user', segments=(TextSegment(text='earlier'),)),)
    delegate = FakeDelegate(DelegatedTurn(text='again'))

    await delegated_handler(FakeStore(FakeTranscript(prior)), delegate).handle(
        request('more'),
        RecordingReply(),
    )

    assert delegate.calls[0]['resume'] is True


async def test_a_runner_runtime_turn_that_runs_out_of_time_says_so() -> None:
    reply = RecordingReply()
    delegate = FakeDelegate(DelegatedTurn(text='', ending='timeout'))

    await delegated_handler(FakeStore(), delegate).handle(request('slow'), reply)

    assert reply.endings == ['timeout']
    assert reply.finished


async def test_a_failed_runner_runtime_turn_tells_the_person_why() -> None:
    store = FakeStore()
    reply = RecordingReply()
    delegate = FakeDelegate(DelegatedTurnError('the runner reported: out of quota'))

    await delegated_handler(store, delegate).handle(request('try'), reply)

    assert reply.fragments == []
    assert [item.code for item in reply.notices] == ['remote_agent_failed']
    assert [item.code for _, item in store.notices] == ['remote_agent_failed']
    assert reply.finished
    assert store.transcript.recorded == [
        (('try',), ''),
    ]


async def test_a_turn_records_the_answering_executor_as_metadata() -> None:
    store = FakeStore()
    reply = RecordingReply()
    delegate = FakeDelegate(
        DelegatedTurn(text='done', executor='workstation/claude/main'),
    )

    await delegated_handler(store, delegate).handle(request('fix'), reply)

    assert reply.fragments == ['done']
    assert store.outputs[-1].answering['executor'] == 'workstation/claude/main'
    assert store.transcript.recorded == [
        (('fix',), 'done'),
    ]


async def test_without_a_fallback_the_person_hears_when_runners_return() -> None:
    store = FakeStore()
    reply = RecordingReply()
    back = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
    delegate = FakeDelegate(
        RunnerUnavailableError('every executor is rate limited', back),
    )

    await delegated_handler(store, delegate).handle(request('fix'), reply)

    assert reply.fragments == []
    assert reply.notices == [
        Notice(code='runner_unavailable_until', params={'retry_at': back.isoformat()}),
    ]
    assert reply.finished
    assert store.prepared == []


async def test_an_api_fallback_answers_when_no_runner_can() -> None:
    store = FakeStore()
    reply = RecordingReply()
    delegate = FakeDelegate(RunnerUnavailableError('no runner claimed the turn'))
    llm = answering('from the API')
    use = (
        ExecutorSelection(executor='workstation/codex/main'),
        'openai/fallback-model',
    )

    await delegated_handler(store, delegate, llm, use=use).handle(
        request('read this'),
        reply,
    )

    assert reply.fragments == ['from the API']
    assert reply.notices == [Notice(code='runner_handover')]
    assert len(store.notices) == 1
    assert reply.finished


def test_an_agent_omits_use_until_defaults_are_resolved() -> None:
    assert AgentConfig(description='d', instructions='i').use is None


async def test_a_runner_runtime_agent_reads_attachments_as_their_text() -> None:
    def attachment(kind: str, hint: str, transcript: str | None) -> PromptAttachment:
        return PromptAttachment.model_validate(
            {
                'kind': kind,
                'mime': 'application/octet-stream',
                'reference': 'blob-1',
                'unique': 'u-1',
                'data': b'',
                'hint': hint,
                'transcript': transcript,
            },
        )

    delegate = FakeDelegate(DelegatedTurn(text='seen'))
    turn = request('').model_copy(
        update={
            'prompts': (
                TurnPrompt(
                    text='',
                    actor='user:1',
                    attachments=(attachment('image', '[image 800x600]', None),),
                ),
                TurnPrompt(
                    text='and this',
                    actor='user:1',
                    attachments=(attachment('audio', '[audio 3s]', 'fix the build'),),
                ),
            ),
        },
    )

    await delegated_handler(FakeStore(), delegate).handle(turn, RecordingReply())

    prompt = str(delegate.calls[0]['prompt'])
    assert '/>\n[image 800x600]' in prompt
    assert 'tz="UTC"/>\nand this\nfix the build' in prompt


class FakeLocalRuns(LocalRunsContract):
    @override
    async def interrupted(
        self,
        channel: str,
        chat: str,
        message: str,
        interaction: UUID | None = None,
    ) -> Interruption:
        raise NotImplementedError

    def __init__(self, *steers: str, cancel: bool = False) -> None:
        self.claim = RunClaim(run=UUID(int=7), number=1)
        self.started = list[tuple[RunOrigin, str, str]]()
        self.steers = list(steers)
        self.cancel = cancel
        self.lapsed = False
        self.ended = list[tuple[LocalOutcome, str | None]]()

    @override
    async def start(
        self,
        origin: RunOrigin,
        prompt: str,
        *,
        source: str,
        timeout_s: int,
        session: AsyncSession | None = None,
    ) -> RunClaim:
        self.started.append((origin, prompt, source))
        return self.claim

    @override
    async def take_steers(self, claim: RunClaim) -> Sequence[RunSteer]:
        taken = tuple(RunSteer(text=text) for text in self.steers)
        self.steers.clear()
        return taken

    @override
    async def cancelled(self, run: UUID) -> bool:
        return self.cancel

    @override
    async def prevent_replay(self, claim: RunClaim) -> None:
        assert claim == self.claim

    @override
    async def hold(self, claim: RunClaim, *, durable: bool = False) -> bool:
        return not self.cancel and not self.lapsed

    @override
    def stopping(self) -> asyncio.Event:
        return asyncio.Event()

    @override
    async def finish(
        self,
        claim: RunClaim,
        outcome: LocalOutcome,
        error: str | None = None,
    ) -> None:
        self.ended.append((outcome, error))


class Unguided:
    async def take(self) -> Sequence[RunSteer]:
        return ()


def tracked_handler(
    llm: FakeLLM | StallingLLM | None,
    runs: FakeLocalRuns,
) -> TurnHandler:
    return TurnHandler(
        llm=FakeModels(llm),
        router=Router(agents(), FakeModels(llm), DEFAULTS, logger=make_logger()),
        sources=ToolSourceRegistry(),
        store=FakeStore(),
        clock=ClockManager(),
        logger=make_logger(),
        runs=runs,
        watch=0.01,
    )


async def test_a_native_turn_is_a_run_that_reads_its_steers() -> None:
    llm = answering('done')
    runs = FakeLocalRuns('keep it short')
    reply = RecordingReply()

    await tracked_handler(llm, runs).handle(request('hello'), reply)

    origin, prompt, source = runs.started[0]
    assert (origin.agent, origin.channel, origin.chat, prompt, source) == (
        'scout',
        'support_bot',
        '4242',
        'hello',
        'chat',
    )
    assert 'keep it short' in str(llm.requests[0].messages)
    assert runs.ended == [('succeeded', None)]
    assert reply.fragments == ['done']
    # NOTE: the reader learns the run's id, to steer or cancel it while it works
    assert len(reply.runs) == 1


async def test_cancelling_a_native_turns_run_stops_the_turn() -> None:
    runs = FakeLocalRuns(cancel=True)
    reply = RecordingReply()

    await tracked_handler(StallingLLM('half '), runs).handle(request('hello'), reply)

    assert runs.ended == [('cancelled', None)]
    assert reply.endings == ['cancelled']
    assert reply.finished


async def test_a_turn_whose_lease_lapsed_stops_and_fails() -> None:
    runs = FakeLocalRuns()
    runs.lapsed = True
    reply = RecordingReply()

    with pytest.raises(TurnLostError):
        await tracked_handler(StallingLLM('half '), runs).handle(
            request('hello'),
            reply,
        )

    assert runs.ended[0][0] == 'failed'
    assert reply.endings == []


async def test_a_native_turn_that_fails_fails_its_run() -> None:
    runs = FakeLocalRuns()

    with pytest.raises(MalformedToolCallError):
        await tracked_handler(
            FakeLLM([[ToolCallChunk(index=0, arguments='{}')]]),
            runs,
        ).handle(request('hello'), RecordingReply())

    assert runs.ended[0][0] == 'failed'


async def test_a_turn_another_run_guides_starts_no_run_of_its_own() -> None:
    runs = FakeLocalRuns()

    with guided(Unguided()):
        await tracked_handler(answering(), runs).handle(
            request('hello'),
            RecordingReply(),
        )

    assert runs.started == []


async def test_a_guided_runner_turn_hands_its_steers_on_and_shows_its_files() -> None:
    drawn = ReplyArtifact(
        blob='b1',
        kind='image',
        mime='image/png',
        size=3,
        data=b'png',
        name='plot.png',
    )
    delegate = FakeDelegate(DelegatedTurn(text='done', artifacts=(drawn,)))
    store = FakeStore()
    reply = RecordingReply()

    class Steers:
        async def take(self) -> Sequence[RunSteer]:
            return (RunSteer(text='use pg 18', account=UUID(int=9)),)

    with guided(Steers()):
        await delegated_handler(store, delegate).handle(request('go'), reply)

    assert delegate.calls[0]['steers'] == (
        RunSteer(text='use pg 18', account=UUID(int=9)),
    )
    assert reply.artifacts == [drawn]


@pytest.mark.parametrize('failed', [False, True])
async def test_output_events_bind_without_a_second_channel_write(failed: bool) -> None:
    from uuid import uuid4

    from app.contracts.channels import InboundMessage
    from app.features.channels.telegram.gateways import BufferedReply

    event_id = uuid4()
    store = FakeStore()
    store.output = AsyncMock(return_value=TranscriptOutput(text=event_id))
    store.delivered = AsyncMock()
    outbox = MagicMock()
    outbox.typing = AsyncMock()
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='support_bot',
            chat='4242',
            id='1',
            event='1',
            kind='message',
            text='input',
        ),
    )
    chunks = [TextChunk(text='answer')]
    chunks.append(
        ToolCallChunk(index=0, arguments='{}')
        if failed
        else FinishChunk(reason='stop'),
    )
    handler = make_handler(FakeLLM([chunks]), store)
    if failed:
        with pytest.raises(MalformedToolCallError):
            await handler.handle(request('input'), reply)
        await reply.abandon()
    else:
        await handler.handle(request('input'), reply)
    store.output.assert_awaited_once()
    assert reply.events == (event_id,)
    store.delivered.assert_not_awaited()
    outbox.service.assert_not_called()


async def test_text_image_and_document_bind_their_saved_events() -> None:
    from uuid import uuid4

    from app.contracts.channels import InboundMessage
    from app.features.channels.telegram.gateways import BufferedReply

    text, image, document = uuid4(), uuid4(), uuid4()
    store = FakeStore()
    store.output = AsyncMock(
        return_value=TranscriptOutput(text=text, artifacts=(image, document)),
    )
    store.delivered = AsyncMock()
    outbox = MagicMock()
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='support_bot',
            chat='4242',
            id='1',
            event='1',
            kind='message',
            text='input',
        ),
    )
    artifacts = (
        ReplyArtifact(
            blob=str(uuid4()),
            kind='image',
            mime='image/png',
            size=1,
            data=b'a',
        ),
        ReplyArtifact(
            blob=str(uuid4()),
            kind='document',
            mime='application/pdf',
            size=1,
            data=b'b',
        ),
    )
    await reply.on_text('answer')
    for artifact in artifacts:
        await reply.on_artifact(artifact)
    turn = request('input').model_copy(
        update={'execution': TranscriptExecution(conversation_id=uuid4(), first_seq=1)},
    )
    await make_handler(None, store)._complete(turn, reply, 'scout', 'answer', artifacts)
    assert reply.events == (text, image, document)
    store.delivered.assert_not_awaited()
    outbox.service.assert_not_called()


async def test_native_prompt_uses_default_time_zone_without_an_account_override() -> (
    None
):
    llm = FakeLLM([[TextChunk(text='done')]])
    handler = configured_handler(llm, FakeStore())
    handler.defaults = DefaultsConfig(time_zone='Asia/Taipei')
    await handler.handle(request('hello'), RecordingReply())
    text = ''.join(
        segment.text
        for message in llm.requests[0].messages
        for segment in message.segments
        if isinstance(segment, TextSegment)
    )
    assert 'Asia/Taipei' in text


async def test_a_prestarted_http_run_does_not_append_the_input_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    handler = make_handler(answering(), store)
    incoming = request('already accepted')
    plan = await handler.plan(incoming)
    accepted = await store.start(
        plan.request,
        'scout',
        origin=plan.origin,
        timeout_s=plan.timeout_s,
    )
    duplicate = AsyncMock(
        side_effect=AssertionError('execution must reuse the committed input'),
    )
    monkeypatch.setattr(store, 'start', duplicate)
    reply = RecordingReply()
    await handler.handle(plan.request.model_copy(update={'execution': accepted}), reply)
    duplicate.assert_not_awaited()
    assert len(store.inputs) == 1
    assert store.prepared
