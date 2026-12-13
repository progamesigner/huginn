import asyncio
import math
from base64 import b64encode
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import override
from uuid import UUID, uuid4

from structlog.contextvars import bound_contextvars, get_contextvars

from app.contracts.channels import ChannelReplyContract, ReplyArtifact, ToolPhase
from app.contracts.runs import (
    DelegatedTurn,
    DelegatedTurnError,
    LocalOutcome,
    LocalRunsContract,
    RunFile,
    RunnerUnavailableError,
    RunSteer,
    TurnDelegateContract,
)
from app.core.watching import stop_when
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    DocumentSegment,
    FinishChunk,
    ImageSegment,
    LLMClient,
    LLMContract,
    Message,
    ModelCapabilities,
    ModelRef,
    Segment,
    TextChunk,
    TextSegment,
    ThinkingChunk,
    ThinkingSegment,
    ToolCallChunk,
    ToolCallSegment,
    ToolResultSegment,
)
from lib.observability import Logger
from lib.temporal import ClockContract, isoformat

from .config import (
    AgentConfig,
    ApiRuntimeConfig,
    DefaultRuntimeConfig,
    DefaultsConfig,
    RunnerRuntimeConfig,
    load_instructions,
    resolve_selection,
)
from .contracts import (
    ExecutionContext,
    HookRegistry,
    RunGuidance,
    ScopedCommandsServiceContract,
    SubagentDefinition,
    SubagentServiceContract,
    SubagentStream,
    ToolSource,
    ToolSourceRegistry,
    TranscriptServiceContract,
    TurnServiceContract,
    TurnStream,
    current_guidance,
    guided,
)
from .entities import (
    RoutedAgent,
    RoutingContext,
    Step,
    ToolExecution,
    TurnInput,
    TurnOutput,
    TurnPrompt,
    TurnRequest,
    TurnScope,
    resolve_budget,
)
from .exceptions import MalformedToolCallError, UnservableModelError
from .execution import current_execution, execution
from .router import Router
from .tooling import ToolSet

_PDF = 'application/pdf'

_GUIDANCE_NOTE = 'New guidance while you work on this: {note}'

_SENT_CONTENT_NOTE = (
    'Content sent by reply_segment, present_options, or ask_user is already visible. '
    'Do not repeat or summarize it in the final reply. An empty final reply is fine.'
)

_UNREACHABLE_NOTE = (
    '\n\nUnavailable for this turn, and not because the agent lacks them: {missing}.'
    ' Any tool they would have offered is absent. Say what you could not reach rather'
    ' than answering as though you had checked it.'
)


def _instructions(
    agent: AgentConfig,
    unreachable: Sequence[str],
    *,
    logger: Logger,
    extra: Sequence[str] = (),
) -> str:
    instructions = '\n\n'.join((load_instructions(agent), *extra))
    if not unreachable:
        return instructions

    # NOTE: this moves the static cache breakpoint
    logger.warning('Telling the model it cannot reach %s', ', '.join(unreachable))
    return instructions + _UNREACHABLE_NOTE.format(missing=', '.join(unreachable))


class AnswerRecorder(TurnStream):
    stream: TurnStream
    artifacts: list[ReplyArtifact]
    fragments: list[str]

    def __init__(self, stream: TurnStream) -> None:
        self.stream = stream
        self.artifacts = []
        self.fragments = []

    @property
    def answer(self) -> str:
        return ''.join(self.fragments)

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        self.artifacts.append(artifact)
        await self.stream.on_artifact(artifact)

    @override
    async def on_routed(self, agent: str) -> None:
        await self.stream.on_routed(agent)

    @override
    async def on_text(self, fragment: str) -> None:
        self.fragments.append(fragment)
        await self.stream.on_text(fragment)

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        await self.stream.on_tool(name, phase)


class ToolCallBuilder:
    id: str
    name: str
    arguments: str

    def __init__(self) -> None:
        self.id = ''
        self.name = ''
        self.arguments = ''


class TurnDraft:
    thinking: list[ThinkingSegment]
    fragments: list[str]
    calls: dict[int, ToolCallBuilder]

    def __init__(self) -> None:
        self.thinking = []
        self.fragments = []
        self.calls = {}

    @property
    def text(self) -> str:
        return ''.join(self.fragments)

    def tool_calls(self) -> tuple[ToolCallSegment, ...]:
        segments = []
        for index, builder in sorted(self.calls.items()):
            if not builder.id:
                raise MalformedToolCallError(
                    f'tool call {builder.name or "<unnamed>"!r} at index {index} '
                    'arrived without a call id',
                )

            segments.append(
                ToolCallSegment(
                    id=builder.id,
                    name=builder.name,
                    arguments=builder.arguments,
                ),
            )

        return tuple(segments)


def _prompt_segments(
    prompt: TurnPrompt,
    capabilities: ModelCapabilities,
    model: str,
    *,
    logger: Logger,
) -> Iterator[Segment]:
    if prompt.text:
        yield TextSegment(text=prompt.text)

    for attachment in prompt.attachments:
        if attachment.kind == 'image' and capabilities.vision:
            yield ImageSegment(
                media_type=attachment.mime,
                data=b64encode(attachment.data).decode('ascii'),
            )
        elif attachment.kind == 'image':
            logger.info(
                'Degrading attachment model=%s kind=image reason=no_vision',
                model,
            )
            yield TextSegment(text=attachment.hint)
        elif attachment.kind == 'document' and attachment.mime == _PDF:
            if capabilities.documents:
                yield DocumentSegment(
                    media_type=_PDF,
                    data=b64encode(attachment.data).decode('ascii'),
                    name=attachment.name,
                )
            else:
                logger.info(
                    'Degrading attachment model=%s kind=document reason=no_documents',
                    model,
                )
                yield TextSegment(text=attachment.transcript or attachment.hint)
        else:
            yield TextSegment(text=attachment.transcript or attachment.hint)


def _delegated_text(prompt: TurnPrompt) -> str:
    # NOTE: the files themselves go as run inputs; the text still says what each one is
    parts = [prompt.text] if prompt.text else []
    parts.extend(item.transcript or item.hint for item in prompt.attachments)
    return '\n'.join(parts)


def _build_messages(turn: TurnInput, *, logger: Logger) -> Iterator[Message]:
    yield Message(
        role='system',
        segments=(TextSegment(text=turn.instructions),),
        cacheable=True,
    )
    for content in turn.dynamic_instructions:
        yield Message(role='system', segments=(TextSegment(text=content),))
    yield from turn.prior_turns
    dt = isoformat(turn.now)
    for prompt in turn.prompts:
        if segments := tuple(
            _prompt_segments(prompt, turn.capabilities, turn.model, logger=logger),
        ):
            header = TextSegment(text=f'[{dt}] ({turn.channel}) {prompt.actor}:\n\n')
            yield Message(role='user', segments=(header, *segments))


def _assistant_message(
    text: str,
    tool_calls: tuple[ToolCallSegment, ...],
    thinking: tuple[ThinkingSegment, ...] = (),
) -> Message:
    segments = (TextSegment(text=text), *tool_calls) if text else tool_calls
    return Message(role='assistant', segments=(*thinking, *segments))


def _tool_result_messages(results: tuple[ToolResultSegment, ...]) -> Iterator[Message]:
    return (Message(role='tool', segments=(result,)) for result in results)


def _guidance_messages(steers: Sequence[RunSteer]) -> Iterator[Message]:
    return (
        Message(
            role='user',
            segments=(TextSegment(text=_GUIDANCE_NOTE.format(note=steer.text)),),
        )
        for steer in steers
    )


def _rolling_breakpoint(history: Sequence[Message]) -> tuple[Message, ...]:
    if not history:
        return ()

    return (*history[:-1], history[-1].model_copy(update={'cacheable': True}))


def _turn_id() -> str:
    # NOTE: whoever opens the turn owns its id -- a channel binds one before the reply
    # boundary it needs the id for, so minting here would give that turn a second name
    bound = get_contextvars().get('turn_id')
    return bound if isinstance(bound, str) else uuid4().hex


async def _execute(
    tools: ToolSet,
    call: ToolCallSegment,
    tool_timeout: float,
    clock: ClockContract,
    sink: TurnStream,
    *,
    logger: Logger,
) -> tuple[ToolResultSegment, ToolExecution]:
    timer = clock.timer()
    await sink.on_tool(call.name, 'started')
    timeout = tool_timeout
    try:
        context = current_execution()
        tool = tools.tools.get(call.name)
        timeout = (
            max(
                0.0,
                context.deadline
                - asyncio.get_running_loop().time()
                - context.budget.min_iteration_budget,
            )
            if context is not None
            and tool is not None
            and tool.execution_policy == 'delegation'
            else tool_timeout
        )
        async with asyncio.timeout(timeout):
            result, artifacts = await tools.execute(call)
    except TimeoutError:
        logger.warning('Tool %s timed out after %.1fs', call.name, timeout)
        result, artifacts = (
            ToolResultSegment(
                tool_call_id=call.id,
                content=f'tool {call.name!r} timed out',
                error=True,
            ),
            (),
        )

    record = ToolExecution(
        name=call.name,
        duration=timer.elapsed().total_seconds(),
        ok=not result.error,
    )
    logger.info(
        'Tool %s finished in %.3fs (ok=%s)',
        record.name,
        record.duration,
        record.ok,
    )
    await sink.on_tool(record.name, 'finished' if record.ok else 'failed')
    # NOTE: after the tool reports, before the model speaks again, so the reader sees
    # the file where the agent produced it rather than tacked onto the end
    for artifact in artifacts:
        await sink.on_artifact(artifact)
    return result, record


async def _execute_calls(
    tools: ToolSet,
    calls: tuple[ToolCallSegment, ...],
    tool_timeout: float,
    clock: ClockContract,
    sink: TurnStream,
    *,
    logger: Logger,
) -> tuple[tuple[ToolResultSegment, ...], Step]:
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(
                _execute(tools, call, tool_timeout, clock, sink, logger=logger),
            )
            for call in calls
        ]
    completed = [task.result() for task in tasks]
    results = tuple(result for result, _ in completed)
    records = tuple(record for _, record in completed)
    return results, Step(tools=records)


async def _consume(
    chunks: AsyncIterator[CompletionChunk],
    sink: TurnStream,
    draft: TurnDraft,
) -> None:
    async for chunk in chunks:
        match chunk:
            case TextChunk(text=fragment):
                draft.fragments.append(fragment)
                await sink.on_text(fragment)
            case ToolCallChunk(index=index, id=id_, name=name, arguments=arguments):
                builder = draft.calls.setdefault(index, ToolCallBuilder())
                if id_ is not None:
                    builder.id = id_
                if name is not None:
                    builder.name = name
                builder.arguments += arguments
            case ThinkingChunk(data=data) if data is not None:
                draft.thinking.append(ThinkingSegment(data=data))
            case FinishChunk():
                pass


def _affordable(deadline: float, minimum: float) -> bool:
    return deadline - asyncio.get_running_loop().time() >= minimum


class AgentRunner:
    logger: Logger
    llm: LLMClient
    tools: ToolSet
    clock: ClockContract

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolSet,
        clock: ClockContract,
        *,
        logger: Logger,
    ) -> None:
        self.logger = logger.bind(component='agents')
        self.llm = llm
        self.tools = tools
        self.clock = clock

    async def run(self, turn: TurnInput, sink: TurnStream) -> TurnOutput:
        with bound_contextvars(turn_id=_turn_id()):
            return await self._process(turn, sink)

    async def _process(self, turn: TurnInput, sink: TurnStream) -> TurnOutput:
        budget = turn.budget
        history = list(_build_messages(turn, logger=self.logger))
        steps = []
        text = ''
        context = current_execution()
        deadline = (
            context.deadline
            if context is not None
            else asyncio.get_running_loop().time() + budget.turn_timeout
        )

        for iteration in range(budget.max_iterations):
            # NOTE: the first iteration always opens -- a turn that never reached the
            # model has nothing to hand back, however little budget it was given
            if iteration and not _affordable(deadline, budget.min_iteration_budget):
                self.logger.warning(
                    'Stopping after %d iterations with under %.1fs of'
                    ' turn_timeout=%.1fs left',
                    iteration,
                    budget.min_iteration_budget,
                    budget.turn_timeout,
                )
                return TurnOutput(
                    text=text,
                    ending='timeout',
                    steps=tuple(steps),
                )

            if (source := current_guidance()) is not None:
                history.extend(_guidance_messages(await source.take()))
            draft = TurnDraft()
            late = list[RunSteer]()
            try:
                async with asyncio.timeout_at(deadline):
                    request = CompletionRequest(
                        model=turn.model,
                        messages=_rolling_breakpoint(history),
                        tools=self.tools.schemas(),
                        max_completion_tokens=turn.max_completion_tokens,
                    )
                    await _consume(self.llm.stream(request), sink, draft)
                    tool_calls = draft.tool_calls()

                    # NOTE: a steer sent while the answer streamed gets one more round
                    if (
                        not tool_calls
                        and iteration + 1 < budget.max_iterations
                        and (source := current_guidance()) is not None
                    ):
                        late = list(await source.take())
                    if not tool_calls and not late:
                        self.logger.info(
                            'Turn completed after %d iterations',
                            iteration + 1,
                        )
                        return TurnOutput(text=draft.text, steps=(*steps, Step()))

                    results, step = (), Step()
                    if tool_calls:
                        self.logger.info(
                            'Iteration %d executing %d tool calls',
                            iteration,
                            len(tool_calls),
                        )
                        results, step = await _execute_calls(
                            self.tools,
                            tool_calls,
                            budget.tool_timeout,
                            self.clock,
                            sink,
                            logger=self.logger,
                        )
            except TimeoutError:
                self.logger.warning(
                    'Turn exceeded turn_timeout=%.1fs; delivering what it had',
                    budget.turn_timeout,
                )
                return TurnOutput(
                    text=draft.text or text,
                    ending='timeout',
                    steps=tuple(steps),
                )

            text = draft.text
            steps.append(step)
            history.append(_assistant_message(text, tool_calls, tuple(draft.thinking)))
            history.extend(_tool_result_messages(results))
            history.extend(_guidance_messages(late))

        self.logger.warning(
            'Turn hit max_iterations=%d without finishing',
            budget.max_iterations,
        )
        return TurnOutput(text=text, ending='exhausted', steps=tuple(steps))


class TurnHandler(TurnServiceContract):
    logger: Logger
    clock: ClockContract
    llm: LLMContract
    router: Router
    sources: ToolSourceRegistry
    store: TranscriptServiceContract
    defaults: DefaultsConfig
    default_max_completion_tokens: int | None

    def __init__(
        self,
        llm: LLMContract,
        router: Router,
        sources: ToolSourceRegistry,
        store: TranscriptServiceContract,
        clock: ClockContract,
        defaults: DefaultsConfig | None = None,
        default_max_completion_tokens: int | None = None,
        *,
        logger: Logger,
        hooks: HookRegistry | None = None,
        commands: ScopedCommandsServiceContract | None = None,
        delegate: TurnDelegateContract | None = None,
        runs: LocalRunsContract | None = None,
        watch: float = 2.0,
    ) -> None:
        self.commands = commands
        self.delegate = delegate
        self.runs = runs
        self.watch = watch
        self.hooks = hooks or HookRegistry()
        self.logger = logger.bind(component='turns')
        self.clock = clock
        self.defaults = defaults or DefaultsConfig()
        self.default_max_completion_tokens = default_max_completion_tokens
        self.llm = llm
        self.router = router
        self.sources = sources
        self.store = store

    @override
    async def handle(self, request: TurnRequest, reply: ChannelReplyContract) -> None:
        if not request.prompts:
            self.logger.info('Nothing to answer for chat %s', request.chat)
            return

        if self.commands is not None:
            try:
                request = await self.commands.resolve(request)
            except ValueError as error:
                await reply.on_text(str(error))
                await reply.finish()
                return

        context = RoutingContext(current=request.prompts)
        selection = request.policy.selection
        if (
            request.policy.agent is None
            and selection is not None
            and selection.history_limit
        ):
            turns, summary = await self.store.recent_turns(
                request.channel,
                request.chat,
                selection.history_limit,
            )
            context = RoutingContext(
                current=request.prompts,
                turns=turns,
                summary=summary,
            )

        agent = await self.router.resolve(
            request.policy,
            request.chat,
            context,
        )
        await reply.on_routed(agent.name)
        if isinstance(agent.config.runtime, RunnerRuntimeConfig):
            try:
                await self._delegate(request, reply, agent, agent.config.runtime)
                return
            except RunnerUnavailableError as error:
                fallback = _fallback(agent)
                if fallback is None:
                    await self._unavailable(request, reply, agent, error)
                    return
                agent = fallback
                await reply.on_text(
                    f'Runners are unavailable ({error.reason}); answering with the API.\n\n',
                )

        await self._tracked(request, reply, agent)

    async def _tracked(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
        agent: RoutedAgent,
    ) -> None:
        """The native turn as a run, so the chat can list, steer and cancel it."""
        # NOTE: a turn that some run already guides, such as a trigger's, is that run
        if self.runs is None or current_guidance() is not None:
            await self._native(request, reply, agent)
            return
        runs = self.runs
        run = await runs.start(
            _turn_scope(request, agent.name, logger=self.logger).run_origin(),
            '\n\n'.join(filter(None, map(_delegated_text, request.prompts))),
            source='chat',
            timeout_s=math.ceil(
                resolve_budget(agent.config, self.defaults).turn_timeout,
            ),
        )
        await reply.on_run(run)
        with guided(RunGuidance(runs, run)):
            turn = asyncio.create_task(self._native(request, reply, agent))
        try:
            outcome, error = await self._watched(turn, runs, run, reply)
        except Exception as failure:
            await asyncio.shield(
                runs.finish(run, 'failed', str(failure) or type(failure).__name__),
            )
            raise
        except asyncio.CancelledError:
            # NOTE: whoever holds the turn stopped it, such as a chat client's cancel
            await asyncio.shield(runs.finish(run, 'cancelled'))
            raise
        await runs.finish(run, outcome, error)

    async def _watched(
        self,
        turn: asyncio.Task[None],
        runs: LocalRunsContract,
        run: UUID,
        reply: ChannelReplyContract,
    ) -> tuple[LocalOutcome, str | None]:
        """How the turn ended; one whose run was cancelled is stopped and says so."""
        stopped = await stop_when(
            turn,
            lambda: runs.cancelled(run),
            self.watch,
            logger=self.logger,
        )
        if not stopped:
            turn.result()
            return 'succeeded', None
        self.logger.info('Stopped the turn of cancelled run %s', run)
        await reply.unfinished('cancelled')
        await reply.finish()
        return 'cancelled', None

    async def _native(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
        agent: RoutedAgent,
    ) -> None:
        ref = resolve_selection(
            agent.config.provider,
            agent.config.model,
            self.defaults,
        )
        client = self.llm.client_for(ref)
        if client is None:
            raise UnservableModelError(
                f'model {ref.model!r} has no configured provider',
            )

        await self._run(request, reply, agent, ref, client)
        # NOTE: after the turn's transaction, and never a reason to fail a delivered
        # answer -- compaction is housekeeping the next turn benefits from
        try:
            await self.store.maintain(request.channel, request.chat, agent.name, ref)
        except Exception:
            self.logger.exception(
                'Could not compact the conversation for %s',
                request.chat,
            )

    async def _run(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
        agent: RoutedAgent,
        ref: ModelRef,
        client: LLMClient,
    ) -> None:
        history = await self.store.history(request.channel, request.chat)
        witness = AnswerRecorder(reply)
        deadline = None
        try:
            document_blobs = await self.store.document_blobs(
                request.channel,
                request.chat,
            )
            scope = _turn_scope(request, agent.name, document_blobs, logger=self.logger)
            budget = resolve_budget(agent.config, self.defaults)
            limit = (
                request.max_completion_tokens
                or agent.config.max_completion_tokens
                or self.default_max_completion_tokens
            )
            context = ExecutionContext(
                deadline=asyncio.get_running_loop().time() + budget.turn_timeout,
                semaphore=asyncio.Semaphore(agent.config.subagents.max_concurrency),
                scope=scope,
                model=ref,
                budget=budget,
                max_completion_tokens=limit,
                tools={},
                user_messages=tuple(
                    prompt for prompt in request.prompts if prompt.origin == 'user'
                ),
            )
            with execution(context):
                async with asyncio.timeout_at(context.deadline) as deadline:
                    tools, unreachable = await build_tool_set(
                        self.sources.sources(),
                        agent.config,
                        scope,
                        request.denied_tools,
                        logger=self.logger,
                    )
                    extra = []
                    if any(
                        tool.name in {'reply_segment', 'present_options', 'ask_user'}
                        for tool in tools.tools.values()
                    ):
                        extra.append(_SENT_CONTENT_NOTE)
                    missing_hooks = []
                    for source in self.hooks.sources():
                        harvest = await source.collect(agent.config, scope)
                        if harvest.content:
                            extra.append(harvest.content)
                        missing_hooks.extend(harvest.unreachable)
                    context.tools = tools.tools
                    runner = AgentRunner(client, tools, self.clock, logger=self.logger)
                    output = await runner.run(
                        TurnInput(
                            instructions=_instructions(
                                agent.config,
                                (*unreachable, *missing_hooks),
                                logger=self.logger,
                                extra=extra,
                            ),
                            prompts=request.prompts,
                            model=ref.model,
                            capabilities=self.llm.capabilities(ref),
                            now=self.clock.now(),
                            channel=request.channel,
                            prior_turns=history,
                            max_completion_tokens=(
                                request.max_completion_tokens
                                or agent.config.max_completion_tokens
                                or self.default_max_completion_tokens
                            ),
                            budget=budget,
                            dynamic_instructions=tuple(tools.dynamic_instructions),
                        ),
                        witness,
                    )
        except TimeoutError:
            if deadline is None or not deadline.expired():
                # A dependency's own timeout is a failure, not the turn deadline.
                await self._salvage(
                    request,
                    agent.name,
                    witness.answer,
                    witness.artifacts,
                )
                raise
            output = TurnOutput(text=witness.answer, ending='timeout')
        except Exception:
            await self._salvage(
                request,
                agent.name,
                witness.answer,
                witness.artifacts,
            )
            raise

        if not output.completed:
            self.logger.info('Turn ended %s for chat %s', output.ending, request.chat)
            await reply.unfinished(output.ending)

        await reply.finish()
        await self.store.record(
            request.channel,
            request.chat,
            agent.name,
            request.prompts,
            output.text,
            witness.artifacts,
        )

    async def _delegate(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
        agent: RoutedAgent,
        runtime: RunnerRuntimeConfig,
    ) -> None:
        if self.delegate is None:
            raise UnservableModelError(f'agent {agent.name!r} needs a runner here')
        scope = _turn_scope(request, agent.name, logger=self.logger)
        # NOTE: an empty transcript means a new chat or a /new, so the remote session
        # starts over too
        history = await self.store.history(request.channel, request.chat)
        try:
            output = await self.delegate.run(
                scope.run_origin(),
                runtime.executors,
                '\n\n'.join(filter(None, map(_delegated_text, request.prompts))),
                instructions=_instructions(
                    agent.config,
                    (),
                    logger=self.logger,
                    extra=(_SENT_CONTENT_NOTE,) if agent.config.tools else (),
                ),
                resume=bool(history),
                timeout_s=math.ceil(
                    resolve_budget(agent.config, self.defaults).turn_timeout,
                ),
                claim_timeout_s=math.ceil(runtime.claim_timeout),
                files=tuple(
                    RunFile(mime=item.mime, data=item.data, name=item.name)
                    for prompt in request.prompts
                    for item in prompt.attachments
                ),
                guidance=None
                if (source := current_guidance()) is None
                else source.take,
                on_run=reply.on_run,
            )
        except DelegatedTurnError as error:
            output = DelegatedTurn(text=f'The remote agent failed: {error}')

        text = output.text
        # NOTE: a later executor is a different harness or account, so the person hears it
        if text and output.executor not in {None, runtime.executor}:
            text = f'{text}\n\n(answered on {output.executor})'
        if text:
            await reply.on_text(text)
        for artifact in output.artifacts:
            await reply.on_artifact(artifact)
        if output.ending != 'complete':
            self.logger.info(
                'Delegated turn ended %s for chat %s',
                output.ending,
                request.chat,
            )
            await reply.unfinished(output.ending)
        await reply.finish()
        await self.store.record(
            request.channel,
            request.chat,
            agent.name,
            request.prompts,
            text,
            output.artifacts,
        )

    async def _unavailable(
        self,
        request: TurnRequest,
        reply: ChannelReplyContract,
        agent: RoutedAgent,
        error: RunnerUnavailableError,
    ) -> None:
        text = f'No runner can take this now: {error.reason}.'
        if error.retry_at is not None:
            text += f' The first executor is back at {isoformat(error.retry_at)}.'
        await reply.on_text(text)
        await reply.finish()
        await self.store.record(
            request.channel,
            request.chat,
            agent.name,
            request.prompts,
            text,
        )

    async def _salvage(
        self,
        request: TurnRequest,
        agent: str,
        answer: str,
        artifacts: Sequence[ReplyArtifact],
    ) -> None:
        try:
            await self.store.record(
                request.channel,
                request.chat,
                agent,
                request.prompts,
                answer,
                artifacts,
            )
        except Exception:
            self.logger.exception(
                'Could not record the failed turn for %s',
                request.chat,
            )


def _fallback(agent: RoutedAgent) -> RoutedAgent | None:
    """The agent answering natively when its runners are gone, or None without one."""
    fallback = agent.config.fallback
    if fallback is None or isinstance(fallback, RunnerRuntimeConfig):
        return None
    update = dict[str, object](runtime=DefaultRuntimeConfig(), fallback=None)
    if isinstance(fallback, ApiRuntimeConfig):
        update |= {
            name: value
            for name, value in fallback.model_dump(exclude={'kind'}).items()
            if value is not None
        }
    return agent.model_copy(update={'config': agent.config.model_copy(update=update)})


async def build_tool_set(
    sources: Sequence[ToolSource],
    agent: AgentConfig,
    scope: TurnScope,
    denied: frozenset[str] = frozenset(),
    *,
    logger: Logger,
) -> tuple[ToolSet, tuple[str, ...]]:
    tools = ToolSet(logger=logger)
    unreachable = []
    for source in sources:
        harvest = await source.collect(agent, scope)
        unreachable.extend(harvest.unreachable)
        tools.dynamic_instructions.extend(harvest.context)
        for name, tool in harvest.tools:
            if name in denied:
                logger.info('Tool %s is denied for this turn', name)
                continue

            tools.add(name, tool)

    return tools, tuple(unreachable)


def _turn_scope(
    request: TurnRequest,
    agent: str,
    document_blobs: frozenset[str] = frozenset(),
    *,
    logger: Logger,
) -> TurnScope:
    prompt = request.prompts[-1]
    accounts = {item.account for item in request.prompts}
    account = prompt.account
    handle = prompt.handle
    display_name = prompt.display_name
    memory_scope = prompt.memory_scope
    bindings = prompt.bindings
    if len(accounts) > 1:
        logger.info('Withholding account-bound tools: the turn mixes accounts')
        account = None
        handle = None
        display_name = None
        memory_scope = None
        bindings = ()
    return TurnScope(
        run_id=source.run
        if isinstance((source := current_guidance()), RunGuidance)
        else None,
        run_depth=request.run_depth,
        message_id=prompt.message_id,
        actor=prompt.actor,
        agent=agent,
        channel=request.channel,
        chat=request.chat,
        account=account,
        handle=handle,
        display_name=display_name,
        memory_scope=memory_scope,
        bindings=bindings,
        document_blobs=document_blobs,
    )


class SubagentRunner(SubagentServiceContract):
    def __init__(
        self,
        llm: LLMContract,
        clock: ClockContract,
        *,
        logger: Logger,
    ) -> None:
        self.llm = llm
        self.clock = clock
        self.logger = logger.bind(component='subagents')

    @override
    async def execute(
        self,
        definition: SubagentDefinition,
        task: str,
        context: ExecutionContext,
        stream: TurnStream | None = None,
    ) -> TurnOutput:
        if context.depth >= 1:
            raise ValueError('nested delegation is disabled')
        model = definition.model or context.model.model
        parent = self.llm.provider_for(context.model)
        ref = ModelRef(
            model=model,
            provider=parent.name if parent is not None else context.model.provider,
        )
        child = self.llm.provider_for(ref)
        client = self.llm.client_for(ref)
        if (
            parent is None
            or child is None
            or child.name != parent.name
            or client is None
        ):
            raise ValueError('subagent model is not available from the parent provider')
        if definition.tools is not None and not set(definition.tools).issubset(
            context.tools,
        ):
            raise ValueError('subagent requests tools unavailable to its parent')
        selected = {
            name: tool
            for name, tool in context.tools.items()
            if tool.inherits_to_child
            and tool.execution_policy != 'delegation'
            and not tool.writes_brief
            and (definition.tools is None or name in definition.tools)
        }
        deadline = context.deadline - context.budget.min_iteration_budget
        if definition.turn_timeout is not None:
            deadline = min(
                deadline,
                asyncio.get_running_loop().time() + definition.turn_timeout,
            )
        if (
            deadline - asyncio.get_running_loop().time()
            < context.budget.min_iteration_budget
        ):
            raise ValueError('insufficient time to delegate and collect an answer')
        limits = [
            limit
            for limit in (
                definition.max_completion_tokens,
                context.max_completion_tokens,
            )
            if limit is not None
        ]
        budget = context.budget.model_copy(
            update={
                'max_iterations': min(
                    definition.max_iterations or context.budget.max_iterations,
                    context.budget.max_iterations,
                ),
                'turn_timeout': deadline - asyncio.get_running_loop().time(),
            },
        )
        child_context = ExecutionContext(
            deadline=deadline,
            semaphore=context.semaphore,
            scope=context.scope.model_copy(update={'document_blobs': frozenset()}),
            model=ref,
            budget=budget,
            max_completion_tokens=min(limits) if limits else None,
            tools=selected,
            depth=1,
        )
        with execution(child_context), guided(None):
            return await AgentRunner(
                client,
                ToolSet(selected, logger=self.logger),
                self.clock,
                logger=self.logger,
            ).run(
                TurnInput(
                    instructions=definition.instructions,
                    prompts=(
                        TurnPrompt(
                            text=task,
                            actor=context.scope.actor,
                            origin='delegated',
                        ),
                    ),
                    model=model,
                    now=self.clock.now(),
                    channel=context.scope.channel,
                    capabilities=self.llm.capabilities(ref),
                    max_completion_tokens=child_context.max_completion_tokens,
                    budget=budget,
                ),
                stream or SubagentStream(),
            )
