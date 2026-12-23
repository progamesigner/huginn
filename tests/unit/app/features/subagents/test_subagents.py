import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Literal, override

import pytest
from pydantic import JsonValue, SecretStr

from app.features.agents.config import (
    AgentConfig,
    SubagentDefinitionConfig,
    SubagentsConfig,
)
from app.features.agents.contracts import (
    ExecutionContext,
    SubagentDefinition,
    SubagentServiceContract,
    Tool,
    ToolResult,
    TurnStream,
)
from app.features.agents.entities import TurnBudget, TurnOutput, TurnScope
from app.features.agents.execution import execution
from app.features.agents.services import SubagentRunner
from app.features.assets.config import AssetsConfig, FilesystemAssetSourceConfig
from app.features.assets.entities import Asset, AssetKind
from app.features.assets.services import AssetsService
from app.features.subagents.tools import SubagentToolSource
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    FinishReason,
    LLMClient,
    LLMContract,
    ModelRef,
    ProviderConfig,
    TextChunk,
    ToolCallChunk,
)
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_agent_runner import (
    EchoTool,
    FakeLLM,
    StallingLLM,
)


def context(
    *,
    seconds: float = 60,
    concurrency: int = 1,
    tools: dict[str, Tool] | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        deadline=asyncio.get_running_loop().time() + seconds,
        semaphore=asyncio.Semaphore(concurrency),
        scope=TurnScope(
            agent='parent',
            actor='alice',
            channel='bot',
            chat='42',
            handle='new-handle',
            memory_scope='existing-user',
            document_blobs=frozenset({'private'}),
        ),
        model=ModelRef(model='parent', provider='upstream'),
        budget=TurnBudget(min_iteration_budget=0.02, max_iterations=2),
        max_completion_tokens=100,
        tools=tools or {},
    )


class Models(LLMContract):
    def __init__(self, client: LLMClient) -> None:
        self.client = client

    @override
    def client_for(self, ref: ModelRef) -> LLMClient | None:
        return self.client if self.provider_for(ref) else None

    @override
    def provider_for(self, ref: ModelRef) -> ProviderConfig | None:
        return (
            ProviderConfig(
                name='upstream',
                adapter='openai',
                api_key=SecretStr('test'),
                models=('parent', 'child'),
            )
            if ref.model in {'parent', 'child'} and ref.provider in {None, 'upstream'}
            else None
        )


class Forbidden(EchoTool):
    execution_policy = 'delegation'


class BriefWrite(EchoTool):
    writes_brief = True


class Document(EchoTool):
    inherits_to_child = False


async def test_real_child_runner_uses_only_task_and_restricts_tools_and_limits() -> (
    None
):
    llm = FakeLLM([[TextChunk(text='child final')]])
    runner = SubagentRunner(Models(llm), FakeClock(), logger=make_logger())
    parent = context(
        tools={
            'echo': EchoTool(),
            'nested': Forbidden(),
            'brief': BriefWrite(),
            'document': Document(),
        },
    )
    result = await runner.execute(
        SubagentDefinition(
            name='review',
            source='config',
            instructions='review carefully',
            model='upstream/child',
            max_iterations=99,
            max_completion_tokens=999,
        ),
        'self-contained task',
        parent,
    )
    assert result.text == 'child final'
    request = llm.requests[0]
    assert request.model == 'child'
    assert request.max_completion_tokens == 100
    assert 'private' not in str(request.messages)
    assert 'self-contained task' in str(request.messages)
    assert [
        tool['function']['name']
        for tool in request.tools
        if isinstance(tool, dict) and isinstance(tool['function'], dict)
    ] == ['echo']
    assert len(request.messages) == 2


@pytest.mark.parametrize('reason', ['depth', 'model', 'tool', 'budget'])
async def test_refused_delegation_makes_no_child_llm_call(reason: str) -> None:
    llm = FakeLLM([[TextChunk(text='unused')]])
    parent = context(seconds=0.001 if reason == 'budget' else 60)
    if reason == 'depth':
        parent.depth = 1
    definition = SubagentDefinition(
        name='review',
        source='config',
        instructions='review',
        model='upstream/foreign' if reason == 'model' else None,
        tools=('forbidden',) if reason == 'tool' else None,
    )
    with pytest.raises(ValueError, match=r'delegation|model|tools|time'):
        await SubagentRunner(Models(llm), FakeClock(), logger=make_logger()).execute(
            definition,
            'task',
            parent,
        )
    assert not llm.requests


class MeasuringRunner(SubagentServiceContract):
    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.calls = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = 0

    @override
    async def execute(
        self,
        definition: SubagentDefinition,
        task: str,
        context: ExecutionContext,
        stream: TurnStream | None = None,
    ) -> TurnOutput:
        if (
            context.deadline - asyncio.get_running_loop().time()
            < 2 * context.budget.min_iteration_budget
        ):
            raise ValueError('insufficient time')
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.calls.append((definition, task))
        self.started.set()
        try:
            await self.release.wait()
            return TurnOutput(text=definition.instructions)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1


def source(tmp_path: Path, runner: SubagentServiceContract) -> SubagentToolSource:
    settings = AssetsConfig(
        sources={
            'default': FilesystemAssetSourceConfig(kind='filesystem', root=tmp_path),
        },
    )
    assets = AssetsService(settings, None, FakeClock(), logger=make_logger())
    return SubagentToolSource(assets, settings, runner, logger=make_logger())


def configured(allow: tuple[str, ...] = ()) -> AgentConfig:
    return AgentConfig(
        description='parent',
        instructions='help',
        assets=('subagents',),
        subagents=SubagentsConfig(
            allow=allow,
            definitions={
                'review': SubagentDefinitionConfig(
                    description='Review work',
                    instructions='config wins',
                ),
            },
        ),
    )


@pytest.mark.parametrize('concurrency', [1, 2])
async def test_parent_calls_share_a_semaphore_and_cancel_running_and_waiting(
    tmp_path: Path,
    concurrency: int,
) -> None:
    runner = MeasuringRunner()
    parent = context(concurrency=concurrency)
    with execution(parent):
        tool = (
            await source(tmp_path, runner).collect(configured(), parent.scope)
        ).tools[0][1]
        tasks = [
            asyncio.create_task(tool.invoke('{"name":"review","task":"task"}'))
            for _ in range(3)
        ]
        await runner.started.wait()
        await asyncio.sleep(0)
        assert runner.peak == concurrency
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert runner.active == 0
    assert runner.cancelled == concurrency


async def test_allow_config_precedence_fresh_vault_body_and_disabled(
    tmp_path: Path,
) -> None:
    folder = tmp_path / 'agents/review'
    folder.mkdir(parents=True)
    path = folder / 'PROMPT.md'
    path.write_text('---\ndescription: Review\n---\nvault original')
    runner = MeasuringRunner()
    runner.release.set()
    src = source(tmp_path, runner)
    parent = context()
    with execution(parent):
        assert not (
            await src.collect(AgentConfig(description='off'), parent.scope)
        ).tools
        denied = (await src.collect(configured(('other',)), parent.scope)).tools[0][1]
        assert 'disallowed' in str(
            await denied.invoke('{"name":"review","task":"task"}'),
        )
        tool = (await src.collect(configured(), parent.scope)).tools[0][1]
        assert await tool.invoke('{"name":"review","task":"task"}') == 'config wins'
        agent = configured().model_copy(
            update={'assets': ('subagents',), 'subagents': SubagentsConfig()},
        )
        tool = (await src.collect(agent, parent.scope)).tools[0][1]
        path.write_text('---\ndescription: Review\n---\nvault edited')
        assert await tool.invoke('{"name":"review","task":"task"}') == 'vault edited'


async def test_child_timeout_returns_a_result_and_preserves_parent_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'time', lambda: clock.monotonic)
    parent = context(seconds=0.2)
    parent_deadline = parent.deadline

    class ExpiringLLM(StallingLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            async for chunk in super().stream(request):
                yield chunk
                # Expire the child only after its stream has started.
                clock.monotonic = parent_deadline - parent.budget.min_iteration_budget

    llm = ExpiringLLM('private draft')
    runner = SubagentRunner(Models(llm), clock, logger=make_logger())
    with execution(parent):
        tool = (
            await source(tmp_path, runner).collect(configured(), parent.scope)
        ).tools[0][1]
        result = await tool.invoke('{"name":"review","task":"task"}')
    assert 'timed out' in str(result) or 'timeout' in str(result)
    assert 'private draft' not in str(result)
    assert len(llm.requests) == 1
    assert parent.deadline == parent_deadline
    assert parent.deadline - loop.time() == pytest.approx(
        parent.budget.min_iteration_budget,
    )


async def test_parent_turn_uses_child_result_without_storing_child_conversation(
    tmp_path: Path,
) -> None:
    from app.features.agents.config import DefaultsConfig
    from app.features.agents.contracts import ToolSourceRegistry
    from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
    from app.features.agents.router import Router
    from app.features.agents.services import TurnHandler
    from lib.llm import Message, TextSegment, ToolCallChunk
    from tests.helpers.replies import RecordingReply
    from tests.unit.app.features.agents.test_turn_handler import (
        FakeStore,
        FakeTranscript,
    )

    llm = FakeLLM(
        [
            [
                ToolCallChunk(
                    index=0,
                    id='delegate',
                    name='agent',
                    arguments='{"name":"review","task":"independent task"}',
                ),
            ],
            [TextChunk(text='child final')],
            [TextChunk(text='parent answer')],
        ],
    )
    models = Models(llm)
    agent = configured().model_copy(
        update={'use': ('upstream/parent', 'unused/later'), 'tool_timeout': 0.001},
    )
    history = (Message(role='user', segments=(TextSegment(text='private history'),)),)
    store = FakeStore(FakeTranscript(history))
    reply = RecordingReply()
    runner = SubagentRunner(models, FakeClock(), logger=make_logger())
    handler = TurnHandler(
        models,
        Router({'parent': agent}, models, logger=make_logger()),
        ToolSourceRegistry(lambda: (source(tmp_path, runner),)),
        store,
        FakeClock(),
        defaults=DefaultsConfig(model='openai/parent'),
        logger=make_logger(),
    )
    await handler.handle(
        TurnRequest(
            channel='bot',
            chat='42',
            policy=RoutingPolicy(agent='parent'),
            prompts=(TurnPrompt(text='Delegate a review', actor='alice'),),
        ),
        reply,
    )
    assert len(llm.requests) == 3
    assert 'private history' in str(llm.requests[0].messages)
    assert 'private history' not in str(llm.requests[1].messages)
    assert 'child final' in str(llm.requests[2].messages)
    assert store.transcript.recorded == [(('Delegate a review',), 'parent answer')]
    assert 'child final' not in str(reply)


async def test_queue_and_slow_prompt_load_spend_the_parent_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / 'agents/review'
    folder.mkdir(parents=True)
    (folder / 'PROMPT.md').write_text(
        '---\nname: review\ndescription: Review\n---\nreview',
    )
    # The loop's own clock, moved by hand: neither wait takes real time.
    loop = asyncio.get_running_loop()
    real = loop.time
    skipped = 0.0
    monkeypatch.setattr(loop, 'time', lambda: real() + skipped)
    llm = FakeLLM([[TextChunk(text='unused')]])
    runner = SubagentRunner(Models(llm), FakeClock(), logger=make_logger())
    src = source(tmp_path, runner)
    # Children must end by 900 s and need 100 s to start.
    parent = context(seconds=1000)
    parent.budget = TurnBudget(min_iteration_budget=100, max_iterations=2)
    with execution(parent):
        tool = (
            await src.collect(
                configured().model_copy(
                    update={'assets': ('subagents',), 'subagents': SubagentsConfig()},
                ),
                parent.scope,
            )
        ).tools[0][1]
        original = src.assets.load

        async def slow_load(
            source: str,
            kind: AssetKind,
            name: str,
            scope: Mapping[str, JsonValue],
        ) -> Asset | None:
            nonlocal skipped
            skipped += 850
            return await original(source, kind, name, scope)

        monkeypatch.setattr(src.assets, 'load', slow_load)
        result = await tool.invoke('{"name":"review","task":"task"}')
        assert 'refused' in str(result)
    assert not llm.requests

    waiting = asyncio.Event()

    class Queue(asyncio.Semaphore):
        @override
        async def acquire(self) -> Literal[True]:
            waiting.set()
            return await super().acquire()

    queued = context(seconds=1000)
    queued.budget = parent.budget
    queued.semaphore = Queue(0)
    with execution(queued):
        tool = (await src.collect(configured(), queued.scope)).tools[0][1]
        call = asyncio.create_task(tool.invoke('{"name":"review","task":"task"}'))
        await waiting.wait()
        skipped += 950
        assert 'timed out' in str(await call)
    assert not llm.requests


async def test_files_a_child_produces_reach_the_parent_turn(tmp_path: Path) -> None:
    from lib.llm import ToolCallChunk
    from tests.unit.app.features.agents.test_agent_runner import ARTIFACT, DrawTool

    llm = FakeLLM(
        [
            [ToolCallChunk(index=0, id='draw', name='draw', arguments='{}')],
            [TextChunk(text='chart attached')],
        ],
    )
    runner = SubagentRunner(Models(llm), FakeClock(), logger=make_logger())
    parent = context(tools={'draw': DrawTool()})
    with execution(parent):
        tool = (
            await source(tmp_path, runner).collect(configured(), parent.scope)
        ).tools[0][1]
        result = await tool.invoke('{"name":"review","task":"draw a chart"}')
    assert isinstance(result, ToolResult)
    assert result.text == 'chart attached'
    assert result.artifacts == (ARTIFACT,)


async def test_inline_definitions_work_without_assets_or_a_library() -> None:
    runner = MeasuringRunner()
    runner.release.set()
    settings = AssetsConfig()
    src = SubagentToolSource(
        AssetsService(settings, None, FakeClock(), logger=make_logger()),
        settings,
        runner,
        logger=make_logger(),
    )
    agent = configured().model_copy(update={'assets': ()})
    parent = context()
    with execution(parent):
        harvest = await src.collect(agent, parent.scope)
        assert (
            await harvest.tools[0][1].invoke('{"name":"review","task":"task"}')
            == 'config wins'
        )


@pytest.mark.parametrize(
    ('reason', 'told'),
    [('error', 'the model reported an error'), ('length', 'output limit')],
)
async def test_an_unfinished_child_answer_is_reported_as_a_failure(
    tmp_path: Path,
    reason: FinishReason,
    told: str,
) -> None:
    # A cut-off tool call must not run either.
    call = ToolCallChunk(index=0, id='c', name='echo', arguments='{"text":"x"}')
    for chunks in ([TextChunk(text='half an ans')], [call]):
        llm = FakeLLM([[*chunks, FinishChunk(reason=reason)]])
        runner = SubagentRunner(Models(llm), FakeClock(), logger=make_logger())
        parent = context(tools={'echo': EchoTool()})
        with execution(parent):
            harvest = await source(tmp_path, runner).collect(
                configured(),
                parent.scope,
            )
            result = await harvest.tools[0][1].invoke('{"name":"review","task":"t"}')
        assert told in str(result)
        assert 'half an ans' not in str(result)
        assert len(llm.requests) == 1
