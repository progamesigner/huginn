import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.contracts.auth import RouterEngine
from app.contracts.channels import AttachmentKind, TurnEnding
from app.contracts.runs import RunClaim, RunOrigin
from app.contracts.workflows import WorkflowStart
from app.core.config.types import ScalarValue, parse_service_binding
from app.core.history import ExternalSource
from app.core.schema import AppEntity, AppValue
from lib.llm import Effort, Message, ModelCapabilities

from .config import (
    AgentConfig,
    BindingSource,
    DefaultsConfig,
    RouterConfig,
    parse_model_ref,
)

_DEFAULT_MAX_ITERATIONS = 10
_DEFAULT_TURN_TIMEOUT = 300.0
_DEFAULT_TOOL_TIMEOUT = 60.0
_DEFAULT_MIN_ITERATION_BUDGET = 15.0

# NOTE: the stored result of a call that was stopped before it answered
CUT_OFF = 'cancelled'


class ShadowPolicy(AppValue):
    model: Annotated[str, Field()]
    provider: Annotated[str | None, Field()] = None


class SelectionPolicy(AppValue):
    fallback: Annotated[str, Field()]
    engine: Annotated[RouterEngine, Field()] = 'llm'
    history_turns: Annotated[int | None, Field()] = None
    model: Annotated[str | None, Field()] = None
    provider: Annotated[str | None, Field()] = None
    allowed: Annotated[frozenset[str], Field()] = frozenset()
    min_confidence: Annotated[float | None, Field()] = None
    min_margin: Annotated[float | None, Field()] = None
    shadow: Annotated[ShadowPolicy | None, Field()] = None

    @property
    def history_limit(self) -> int:
        if self.history_turns is not None:
            return self.history_turns
        return 6 if self.engine == 'decision' else 0


def selection_policy(
    router: RouterConfig,
    agents: tuple[str, ...],
) -> SelectionPolicy:
    ref = None if router.model is None else parse_model_ref(router.model)
    shadow = None if router.shadow is None else parse_model_ref(router.shadow.model)
    return SelectionPolicy(
        fallback=router.fallback,
        engine=router.engine,
        history_turns=router.history_turns,
        model=None if ref is None else ref.model,
        provider=None if ref is None else ref.provider,
        allowed=frozenset(agents),
        min_confidence=router.min_confidence,
        min_margin=router.min_margin,
        shadow=(
            None
            if shadow is None
            else ShadowPolicy(
                model=shadow.model,
                provider=shadow.provider,
            )
        ),
    )


class RoutingPolicy(AppValue):
    agent: Annotated[str | None, Field()] = None
    selection: Annotated[SelectionPolicy | None, Field()] = None
    allowed: Annotated[frozenset[str], Field()] = frozenset()


class RoutedAgent(AppValue):
    name: Annotated[str, Field()]
    config: Annotated[AgentConfig, Field()]


class PromptAttachment(AppValue):
    kind: Annotated[AttachmentKind, Field()]
    mime: Annotated[str, Field()]
    reference: Annotated[str, Field()]
    unique: Annotated[str, Field()]
    data: Annotated[bytes, Field()]
    hint: Annotated[str, Field()]
    name: Annotated[str | None, Field()] = None
    transcript: Annotated[str | None, Field()] = None
    document_text: Annotated[str | None, Field()] = None


class TurnPrompt(AppValue):
    update_id: int | None = None
    event_id: UUID | None = None
    reply_to: str | None = None
    source: ExternalSource | None = None
    interaction_id: UUID | None = None
    # NOTE: an `interaction` answer wraps model-written text, so it asks for nothing itself
    origin: Annotated[
        Literal['user', 'template', 'delegated', 'interaction'],
        Field(),
    ] = 'user'
    original_text: Annotated[str | None, Field()] = None
    message_id: Annotated[str | None, Field()] = None
    text: Annotated[str, Field()]
    actor: Annotated[str, Field()]
    attachments: Annotated[tuple[PromptAttachment, ...], Field()] = ()
    account: Annotated[str | None, Field()] = None
    handle: Annotated[str | None, Field()] = None
    display_name: Annotated[str | None, Field()] = None
    language_code: str | None = None
    memory_scope: Annotated[str | None, Field()] = None
    bindings: Annotated[tuple[tuple[str, str, str], ...], Field()] = ()
    exclusive_bindings: Annotated[tuple[tuple[str, str], ...], Field()] = ()

    @property
    def visible(self) -> bool:
        return bool(self.text or self.attachments or self.source is not None)


class RoutingTurn(AppValue):
    agent: Annotated[str, Field()]
    user: Annotated[tuple[str, ...], Field()]
    answer: Annotated[str, Field()]
    attachments: Annotated[tuple[str, ...], Field()] = ()


class RoutingContext(AppValue):
    current: Annotated[tuple[TurnPrompt, ...], Field()]
    turns: Annotated[tuple[RoutingTurn, ...], Field()] = ()
    summary: Annotated[str | None, Field()] = None


class TurnRequest(AppValue):
    input_events: tuple[UUID, ...] = ()
    # NOTE: the turn this one works inside, which it must not outlive
    parent: RunClaim | None = None
    execution: TranscriptExecution | None = None
    conversation_id: UUID | None = None
    # NOTE: the run to answer as; without it the turn starts one of its own
    claim: RunClaim | None = None
    # NOTE: a run that ended and whose result this turn takes up
    agent_run_id: UUID | None = None
    trigger_schedule_id: UUID | None = None
    # NOTE: runs beside the chat's own turn, so it must not share that turn's runner session
    background: bool = False
    run_depth: Annotated[int, Field(ge=0, le=5)] = 0
    channel: Annotated[str, Field()]
    chat: Annotated[str, Field()]
    thread_key: Annotated[str, Field()] = ''
    policy: Annotated[RoutingPolicy, Field()]
    prompts: Annotated[tuple[TurnPrompt, ...], Field()]
    # NOTE: runs in place of the agent's own model loop
    workflow: WorkflowStart | None = None
    denied_tools: Annotated[frozenset[str], Field()] = frozenset()
    # NOTE: accounts of the turn that led to this one; their limits still apply
    participants: Annotated[tuple[str, ...], Field()] = ()
    group: bool = False
    public_group: bool = False
    discussion: tuple[str, ...] = ()
    discussion_rounds: int = Field(default=1, ge=1, strict=True)
    discussion_summary: bool = True
    model: str | None = None
    effort: Effort | None = None
    max_completion_tokens: Annotated[int | None, Field()] = None

    @property
    def run_id(self) -> UUID | None:
        return self.claim.run if self.claim is not None else self.agent_run_id


class TurnScope(AppValue):
    vars: Annotated[dict[str, ScalarValue], Field()] = Field(default_factory=dict)
    run_id: Annotated[UUID | None, Field()] = None
    run_claim: Annotated[RunClaim | None, Field()] = None
    worker: Annotated[bool, Field()] = False
    worker_attempt: Annotated[int | None, Field()] = None
    run_depth: Annotated[int, Field(ge=0, le=5)] = 0
    actor: Annotated[str, Field()]
    agent: Annotated[str, Field()]
    channel: Annotated[str, Field()]
    chat: Annotated[str, Field()]
    thread_key: Annotated[str, Field()] = ''
    message_id: Annotated[str | None, Field()] = None
    account: Annotated[str | None, Field()] = None
    handle: Annotated[str | None, Field()] = None
    display_name: Annotated[str | None, Field()] = None
    language_code: str | None = None
    memory_scope: Annotated[str | None, Field()] = None
    bindings: Annotated[tuple[tuple[str, str, str], ...], Field()] = ()
    exclusive_bindings: Annotated[tuple[tuple[str, str], ...], Field()] = ()
    document_blobs: Annotated[frozenset[str], Field()] = frozenset()
    denied_tools: Annotated[frozenset[str], Field()] = frozenset()
    participants: Annotated[tuple[str, ...], Field()] = ()

    def run_origin(self) -> RunOrigin:
        """Who a run this turn queues acts for, so it borrows the same tools and scope."""
        return RunOrigin(
            run_id=self.run_id,
            run_claim=self.run_claim,
            depth=self.run_depth,
            message_id=self.message_id,
            agent=self.agent,
            actor=self.actor,
            channel=self.channel,
            chat=self.chat,
            account=self.account,
            handle=self.handle,
            display_name=self.display_name,
            language_code=self.language_code,
            memory_scope=self.memory_scope,
            bindings=self.bindings,
            denied_tools=tuple(sorted(self.denied_tools)),
            participants=self.participants,
            thread_key=self.thread_key,
        )

    def service_binding(self, service: str, key: str) -> str | None:
        for bound_service, bound_key, bound_value in self.bindings:
            if bound_service == service and bound_key == key:
                return bound_value
        if service == 'muninn' and key == 'user':
            return self.memory_scope
        return None

    def mixes_people(self) -> bool:
        """Whether limits of anyone but the turn's own account apply as well."""
        return any(person != self.account for person in self.participants)

    def private_binding(self, key: str, source: str) -> bool:
        """Whether what `source` resolves to for `key` is known to be this person's."""
        if source in {'account', 'account.id', 'account.handle'}:
            return True
        service = parse_service_binding(source)
        if source == 'handle':
            if key != 'user' or self.service_binding('muninn', 'user') is None:
                return True
            service = 'muninn', 'user'
        return service in self.exclusive_bindings


_SAFE_BOUND_VALUE = re.compile(r'^[A-Za-z0-9._:-]+$')


def _lookup_binding(key: str, source: BindingSource, scope: TurnScope) -> str | None:
    if (service_key := parse_service_binding(source)) is not None:
        return scope.service_binding(service_key[0], service_key[1])
    match source:
        case 'account' | 'account.id':
            return scope.account
        case 'account.handle':
            return scope.handle
        case 'handle':
            if key == 'user':
                return scope.service_binding('muninn', 'user') or scope.handle
            return scope.handle
        case 'account.display_name':
            return scope.display_name
        case 'actor':
            return scope.actor
        case 'agent' | 'agent.name':
            return scope.agent
        case 'channel' | 'conversation.channel':
            return scope.channel
        case 'chat' | 'conversation.chat_id':
            return scope.chat
        case _:
            return None


def resolve_bindings(
    inject: Mapping[str, JsonValue],
    bind: Mapping[str, BindingSource],
    scope: TurnScope,
) -> dict[str, JsonValue] | None:
    resolved = dict(inject)
    for key, source in bind.items():
        if source.startswith('vars.'):
            name = source.removeprefix('vars.')
            if name not in scope.vars:
                return None
            resolved[key] = scope.vars[name]
            continue
        value = _lookup_binding(key, source, scope)
        if not value or not _SAFE_BOUND_VALUE.fullmatch(value):
            return None
        resolved[key] = value
    return resolved


class ToolExecution(AppValue):
    name: Annotated[str, Field()]
    duration: Annotated[float, Field()]
    ok: Annotated[bool, Field()]


class Step(AppValue):
    tools: Annotated[tuple[ToolExecution, ...], Field()] = ()


class TurnBudget(AppValue):
    max_iterations: Annotated[int, Field()] = _DEFAULT_MAX_ITERATIONS
    turn_timeout: Annotated[float, Field()] = _DEFAULT_TURN_TIMEOUT
    tool_timeout: Annotated[float, Field()] = _DEFAULT_TOOL_TIMEOUT
    min_iteration_budget: Annotated[float, Field()] = _DEFAULT_MIN_ITERATION_BUDGET


def resolve_budget(agent: AgentConfig, defaults: DefaultsConfig) -> TurnBudget:
    default = TurnBudget()
    return TurnBudget(
        max_iterations=(
            agent.max_iterations or defaults.max_iterations or default.max_iterations
        ),
        turn_timeout=(
            agent.turn_timeout or defaults.turn_timeout or default.turn_timeout
        ),
        tool_timeout=agent.tool_timeout or default.tool_timeout,
    )


class TurnInput(AppValue):
    instructions: Annotated[str, Field()]
    prompts: Annotated[tuple[TurnPrompt, ...], Field()]
    model: Annotated[str, Field()]
    now: Annotated[datetime, Field()]
    channel: Annotated[str, Field()]
    capabilities: Annotated[ModelCapabilities, Field()]
    prior_turns: Annotated[tuple[Message, ...], Field()] = ()
    input_headers: tuple[str, ...] = ()
    input_order: tuple[int | Message, ...] = ()
    group: bool = False
    time_zone: str | None = None
    previous_at: datetime | None = None
    dynamic_instructions: Annotated[tuple[str, ...], Field()] = ()
    # NOTE: external content for this turn, outside the system instructions
    context: Annotated[tuple[str, ...], Field()] = ()
    effort: Annotated[Effort | None, Field()] = None
    max_completion_tokens: Annotated[int | None, Field()] = None
    budget: Annotated[TurnBudget, Field()] = Field(default_factory=TurnBudget)


class TurnOutput(AppValue):
    text: Annotated[str, Field()]
    ending: Annotated[TurnEnding, Field()] = 'complete'
    steps: Annotated[tuple[Step, ...], Field()] = ()

    @property
    def completed(self) -> bool:
        return self.ending == 'complete'


class RoutingHistory(AppEntity):
    id: Annotated[str, Field()]
    historical_agent: Annotated[str, Field()]
    context: Annotated[RoutingContext, Field()]
    created_at: Annotated[datetime | None, Field()] = None
    previous_at: Annotated[datetime | None, Field()] = None


class RoutingTarget(AppValue):
    channel: Annotated[str, Field()]
    policy: Annotated[RoutingPolicy, Field()]


class RoutingTargets(AppValue):
    entries: Annotated[Mapping[str, RoutingTarget], Field()]


class DiscussionAnswer(AppValue):
    agent: str
    text: str
    answering: dict[str, JsonValue]


class TranscriptExecution(AppValue):
    discussion_answers: tuple[DiscussionAnswer, ...] = ()
    summary_seq: int | None = None
    answering: dict[str, JsonValue] = Field(default_factory=dict)
    input_headers: tuple[str, ...] = ()
    input_order: tuple[int | Message, ...] = ()
    group: bool = False
    time_zone: str | None = None
    previous_at: datetime | None = None
    last_input_seq: int = 0
    trigger_schedule_id: UUID | None = None
    interaction_id: UUID | None = None
    conversation_id: UUID
    first_seq: int
    claim: RunClaim | None = None
    history: tuple[Message, ...] = ()
    document_blobs: frozenset[str] = frozenset()

    @property
    def run_id(self) -> UUID | None:
        return None if self.claim is None else self.claim.run


class TranscriptOutput(AppValue):
    text: UUID | None = None
    artifacts: tuple[UUID, ...] = ()


class TurnPlan(AppValue):
    request: TurnRequest
    origin: RunOrigin
    timeout_s: int
