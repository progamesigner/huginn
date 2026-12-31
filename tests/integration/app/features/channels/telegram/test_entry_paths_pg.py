"""Whatever starts a turn, only the worker that still holds its run writes for it."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue, SecretStr
from sqlalchemy import delete, func, select, update

from app.contracts.channels import ReplyArtifact
from app.features.agents.entities import TranscriptExecution
from app.features.conversations.services import ConversationTranscriptStore
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventRecord,
)
from app.features.interactions.sources.sqlalchemy import (
    InteractionApprovalRecord,
    InteractionRecord,
)
from app.features.runs.entities import ADMIN
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    ProviderConfig,
    ToolCallChunk,
    ToolCallSegment,
    ToolResultSegment,
)
from tests.unit.app.features.conversations.test_compaction_service import (
    FakeLLMContract,
)

from .test_background_schedules_pg import come_due, save
from .test_crash_cards_pg import Mail, linked, sends
from .test_crash_recovery_pg import (
    _CONFIG,
    _EXECUTOR,
    Bot,
    Model,
    Process,
    asks,
    eventually,
    says,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_SECTIONS = """
api_keys:
  web: {{token: web-key, agents: [busy], agent: busy,
    runs: {{executors: []}}}}
assets: {{sources: {{default: {{kind: filesystem, root: 'ROOT'}}}}}}
workflows: {{agents: [busy]}}
triggers:
  shared: {{kind: generic, token: hook, agent: busy, channel: {channel}, chat: 'CHAT'}}
  each: {{kind: generic, token: hook, agent: busy, channel: {channel}, chat: 'CHAT',
    session: per_delivery}}
tools:
  jobs: {{kind: runs, executors: [workstation/codex/crash]}}
  calls: {{kind: create_callback}}"""
_AGENTS = """
  busy:
    description: works
    instructions: Work.
    tools: [ask, jobs, calls]
    subagents:
      definitions: {{helper: {{description: helps, instructions: Help., tools: [jobs]}}}}
  mailer:
    description: mails
    instructions: Send.
    mcp: {{mail: {{allow: [send]}}}}
    tools: [jobs]
  handy:
    description: delegates
    instructions: Work.
    use: [workstation/codex/crash]
    tools: [jobs]
"""
_WORKFLOW = """---
description: Tidy up
steps:
- {id: tidy, agent: helper, task: Tidy, tools: [jobs]}
---
"""
_HOOK = {'Authorization': 'Bearer hook'}
_LATE = 'The late answer.'
_PROVIDER = ProviderConfig(name='openai', adapter='openai', api_key=SecretStr('x'))

type Round = Sequence[CompletionChunk] | Callable[[], Awaitable[None]]


def calls(tool: str, **arguments: JsonValue) -> tuple[CompletionChunk, ...]:
    chunk = ToolCallChunk(
        index=0,
        id=f'call-{uuid4().hex}',
        name=tool,
        arguments=json.dumps(arguments),
    )
    return (chunk,)


def digs() -> tuple[CompletionChunk, ...]:
    """New work that outlives the turn."""
    return calls('jobs', action='create', kind='dig', prompt='Dig')


class Scripted(Model):
    """Plays its rounds; what the test does between two of them happens in between."""

    def __init__(self, *rounds: Round) -> None:
        super().__init__()
        self.script = list[Round](rounds)

    @override
    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        while self.script and callable(step := self.script[0]):
            self.script.pop(0)
            await cast(Callable[[], Awaitable[None]], step)()
        chunks = self.script.pop(0) if self.script else says(_LATE)
        for chunk in cast(Sequence[CompletionChunk], chunks):
            yield chunk


@dataclass
class Scene:
    """One process whose turns do not notice by themselves that they lost their run."""

    bot: Bot
    process: Process = field(init=False)
    model: Scripted = field(default_factory=Scripted)
    since: datetime = field(default_factory=lambda: datetime.now(UTC))
    turns: list[asyncio.Task[object]] = field(default_factory=list)
    # NOTE: what happens right after the next tool call is on record, before the tool runs
    called: Callable[[], Awaitable[None]] | None = None
    lost: tuple[object, ...] | None = None

    async def unwatched(
        self,
        task: asyncio.Task[object],
        *_: object,
        **__: object,
    ) -> bool:
        self.turns.append(task)
        try:
            await asyncio.wait({task})
        finally:
            task.cancel()
        return False

    async def over(self) -> bool:
        return bool(self.turns) and all(turn.done() for turn in self.turns)

    async def run(self) -> UUID:
        """The outermost run Huginn answers itself."""
        async with self.process.database.session() as session:
            run = await session.scalar(
                select(AgentRunRecord.id)
                .where(
                    AgentRunRecord.runtime_kind == 'api',
                    AgentRunRecord.created_at >= self.since,
                    AgentRunRecord.finished_at.is_(None),
                )
                .order_by(AgentRunRecord.created_at)
                .limit(1),
            )
        assert run is not None
        return run

    async def written(self) -> tuple[list[tuple[str, str]], int]:
        """What the agent said and called, and how much new work it queued."""
        async with self.process.database.session() as session:
            rows = await session.scalars(
                select(EventRecord)
                .join(AgentRunRecord, AgentRunRecord.id == EventRecord.agent_run_id)
                .where(
                    AgentRunRecord.created_at >= self.since,
                    EventRecord.author == 'agent',
                    EventRecord.kind.in_(('message', 'tool_call', 'run_result')),
                )
                .order_by(EventRecord.created_at, EventRecord.seq),
            )
            said = [
                (row.kind, str(body.get('text')))
                for row in rows
                if isinstance(body := row.body, dict)
                and body.get('status') != 'cancelled'
            ]
            queued = await session.scalar(
                select(func.count()).where(
                    AgentRunRecord.created_at >= self.since,
                    AgentRunRecord.kind == 'dig',
                ),
            )
        return said, queued or 0

    async def row(self, run: UUID) -> tuple[object, ...]:
        async with self.process.database.session() as session:
            found = (
                await session.execute(
                    select(
                        AgentRunRecord.status,
                        AgentRunRecord.attempt_count,
                        AgentRunRecord.not_before_at,
                        AgentRunRecord.finished_at,
                    ).where(AgentRunRecord.id == run),
                )
            ).one()
        return tuple(found)

    async def stop(self) -> None:
        run = await self.run()
        async with self.process.database.transaction() as session:
            await RunRepository(session, GUIDManager()).cancel(
                ADMIN,
                run,
                datetime.now(UTC),
            )
        self.lost = (run, None, await self.written())

    async def take_over(self) -> None:
        """Let the lease lapse, and have another worker do what it does then."""
        run, now, guid = await self.run(), datetime.now(UTC), GUIDManager()
        async with self.process.database.transaction() as session:
            changed = await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == run)
                .values(not_before_at=AgentRunRecord.created_at)
                .returning(AgentRunRecord.created_by, AgentRunRecord.topic_key),
            )
            maker, key = changed.one()
            assert maker is not None
            if maker.startswith('trigger:'):
                taken = await TurnRepository(session, guid).claim(
                    now,
                    sources=('trigger:',),
                )
                assert taken is not None
                assert taken.claim.run == run
            elif maker.startswith('schedule:') or (
                key is not None and maker.startswith(('http:', 'telegram:'))
            ):
                turn = await TurnRepository(session, guid).claim(
                    now,
                    sources=(maker.partition(':')[0] + ':',),
                )
                assert turn is not None
                assert turn.claim.run == run
            else:
                await RunRepository(session, guid).sweep(now)
        if maker.startswith('trigger:'):
            await self.answered_elsewhere(run, now)
        self.lost = (run, await self.row(run), await self.written())

    async def take_over_and_stop(self) -> None:
        await self.take_over()
        await self.stop()

    async def answered_elsewhere(self, run: UUID, now: datetime) -> None:
        async with self.process.database.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == run)
                # NOTE: what recording an answer leaves, but not due, so nobody sends it yet
                .values(attempt_count=0, not_before_at=now + timedelta(minutes=5)),
            )

    def after_the_call(self, act: Callable[[], Awaitable[None]]) -> Round:
        async def arm() -> None:
            self.called = act

        return arm


type Entry = Callable[[Scene], Awaitable[None]]


async def message(scene: Scene) -> None:
    await scene.process.receive(1, 'Go')


async def http(scene: Scene) -> None:
    answer = await scene.process.client.post(
        '/v1/events',
        headers={'Authorization': 'Bearer web-key'},
        json={
            'target': {'channel': 'http', 'chat': scene.bot.name},
            'text': 'Go',
            'respond': True,
        },
    )
    assert answer.status_code == 201, answer.text


async def schedule(scene: Scene) -> None:
    await save(scene.process)
    await come_due(scene.process)


async def shared(scene: Scene) -> None:
    await hooked(scene, '/v1/triggers/shared')


async def each(scene: Scene) -> None:
    await hooked(scene, '/v1/triggers/each')


async def callback(scene: Scene) -> None:
    """The person's turn hands out a URL; what is called there is the turn under test."""
    script = scene.model.script
    scene.model.script = [calls('calls'), says('Handed out.')]
    await scene.process.receive(1, 'Tell me when it is there')
    await scene.bot.heard(1)
    await eventually(scene.over)
    told = scene.model.requests[-1].messages[-1].model_dump_json()
    path = '/v1/callbacks/' + told.partition('/v1/callbacks/')[2][:43]
    await begins(scene, script)
    await hooked(scene, path)


async def hooked(scene: Scene, path: str) -> None:
    answer = await scene.process.client.post(path, headers=_HOOK, content='Go')
    assert answer.status_code == 202, answer.text


async def card(scene: Scene) -> None:
    """The person answers a question; the turn that goes on is the one under test."""
    script = scene.model.script
    scene.model.script = [asks('Which one?'), says('Hm.')]
    await scene.process.receive(1, 'Go')
    await scene.bot.heard(2)
    await eventually(scene.over)
    await begins(scene, script)
    await scene.process.receive(2, 'The red one', reply_to=9001)


async def approval(scene: Scene) -> None:
    script = scene.model.script
    scene.model.script = [sends(), says('Please approve.')]
    await scene.process.receive(1, 'Mail Ann')
    await scene.bot.heard(2)
    await eventually(scene.over)
    await begins(scene, script)
    await scene.process.press(2, 9001)


async def begins(scene: Scene, script: list[Round]) -> None:
    await eventually(scene.process.settled)
    scene.turns.clear()
    scene.model.script, scene.since = script, datetime.now(UTC)


async def subagent(scene: Scene) -> None:
    await message(scene)


async def workflow(scene: Scene) -> None:
    await scene.process.command(1, '/tidy')


_ENTRIES = (message, http, schedule, shared, each, callback, card, approval)
_INSIDE = (subagent, workflow)
_AGENT = {approval: 'mailer'}
_FIRST = {
    approval: [sends],
    subagent: [lambda: calls('agent', name='helper', task='Tidy')],
}


def first(entry: Entry) -> list[Round]:
    return [make() for make in _FIRST.get(entry, [])]


@pytest.fixture(autouse=True)
def soon() -> Iterator[None]:
    with patch('app.features.runs.background.POLL', 0.1):
        yield


@pytest.fixture
async def scene(
    request: pytest.FixtureRequest,
    database_url: str,
    redis_url: str,
    tmp_path: Path,
) -> AsyncIterator[Scene]:
    params = getattr(request.node, 'callspec', None)
    entry = params and params.params.get('entry')
    agent = _AGENT.get(entry, 'handy' if entry is None else 'busy')
    bot = Bot(database_url, redis_url, agent, mcp=Mail())
    await linked(bot)
    (tmp_path / 'workflows').mkdir()
    (tmp_path / 'workflows' / 'tidy.md').write_text(_WORKFLOW, encoding='utf-8')
    sections = _SECTIONS.replace('ROOT', str(tmp_path)).replace('CHAT', str(bot.chat))
    config = _CONFIG.replace('\ntools:', sections) + _AGENTS.removeprefix('\n')
    scene, record = Scene(bot), ConversationTranscriptStore.tool_events
    begun = scene.since

    async def tool_events(
        self: ConversationTranscriptStore,
        execution: TranscriptExecution,
        agent: str,
        calls: tuple[ToolCallSegment, ...],
        results: tuple[ToolResultSegment, ...] | None,
        artifacts: Sequence[Sequence[ReplyArtifact]],
    ) -> None:
        await record(self, execution, agent, calls, results, artifacts)
        if results is None and (act := scene.called) is not None:
            scene.called = None
            await act()

    with ExitStack() as patches:
        patches.enter_context(patch(f'{Bot.__module__}._CONFIG', config))
        for place in ('agents.services', 'runs.background'):
            name = f'app.features.{place}.stop_when'
            patches.enter_context(patch(name, scene.unwatched))
        patches.enter_context(
            patch.object(ConversationTranscriptStore, 'tool_events', tool_events),
        )
        # NOTE: without a provider no subagent starts
        provider = patch.object(FakeLLMContract, 'provider_for', return_value=_PROVIDER)
        patches.enter_context(provider)
        async with bot.running(scene.model) as scene.process:
            yield scene
        # NOTE: later tests share the API key, and a sweep would take up the cards left here
        database = DatabaseManager({None: database_url})
        async with database.transaction() as session:
            cards = select(InteractionRecord.id).where(
                InteractionRecord.created_at >= begun,
            )
            await session.execute(
                delete(InteractionApprovalRecord).where(
                    InteractionApprovalRecord.interaction_id.in_(cards),
                ),
            )
            for left in (AgentRunRecord, ConversationRecord):
                await session.execute(delete(left).where(left.created_at >= begun))
        await database.dispose()


async def enter(scene: Scene, entry: Entry, *script: Round) -> None:
    scene.model.script = list(script)
    await entry(scene)
    await eventually(scene.over)


@pytest.mark.parametrize('entry', [*_ENTRIES, *_INSIDE], ids=lambda e: e.__name__)
async def test_a_turn_that_holds_its_run_calls_works_and_answers(
    scene: Scene,
    entry: Entry,
) -> None:
    await enter(scene, entry, *first(entry), digs(), says('Fine.'), says('Fine.'))
    said, queued = await scene.written()
    assert ('message', 'Fine.') in said
    assert queued == 1
    if entry in _INSIDE:
        asked = [str(request.messages[-1]) for request in scene.model.requests]
        assert any('Tidy' in message for message in asked)


@pytest.mark.parametrize(
    'lose',
    [Scene.stop, Scene.take_over],
    ids=lambda f: f.__name__,
)
@pytest.mark.parametrize('moment', ['call', 'work', 'answer'])
@pytest.mark.parametrize('entry', [*_ENTRIES, *_INSIDE], ids=lambda e: e.__name__)
async def test_a_turn_that_lost_its_run_writes_nothing_more(
    scene: Scene,
    entry: Entry,
    moment: str,
    lose: Callable[[Scene], Awaitable[None]],
) -> None:
    async def lost() -> None:
        await lose(scene)

    match moment:
        case 'work' if entry not in _INSIDE:
            script = [scene.after_the_call(lost), digs()]
        case 'answer':
            script = [lost]
        case _:
            script = [lost, digs()]
    await enter(scene, entry, *first(entry), *script)
    assert scene.lost is not None
    run, row, written = scene.lost
    assert await scene.written() == written
    if row is not None:
        assert await scene.row(cast(UUID, run)) == row


_JOBS = 'jobs', dict[str, JsonValue](action='create', kind='dig', prompt='Dig')
# NOTE: the agent has no such tool of its own, so the runner is lent Huginn's
_SCHEDULES = (
    'schedules',
    dict[str, JsonValue](
        action='create',
        rrule='FREQ=DAILY',
        timezone='UTC',
        prompt='Dig',
    ),
)


async def works(
    scene: Scene,
    call: tuple[str, dict[str, JsonValue]],
    *,
    before: Callable[[], Awaitable[None]],
) -> str:
    """A runner takes the person's turn, calls a tool of the agent and answers."""
    await scene.process.receive(1, 'Go')
    client = scene.process.client
    taken = await client.post(
        '/v1/attempts',
        headers={'Authorization': 'Bearer runner-key'},
        json={'executors': [_EXECUTOR], 'wait': 30},
    )
    held = taken.json()
    token = {'Authorization': f'Bearer {held["token"]}'}
    await before()
    told = await client.post(
        '/v1/worker/mcp',
        headers={**token, 'Accept': 'application/json, text/event-stream'},
        json={
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'tools/call',
            'params': {'name': call[0], 'arguments': call[1]},
        },
    )
    done = await client.put(
        f'/v1/attempts/{held["attempt"]["id"]}/result',
        headers=token,
        json={'status': 'succeeded', 'output': {'text': 'Fine.'}},
    )
    assert done.status_code == 200, done.text
    await eventually(scene.over)
    return told.text


@pytest.mark.parametrize('call', [_JOBS, _SCHEDULES], ids=lambda call: call[0])
async def test_a_runner_works_and_answers_for_a_turn_that_holds_its_run(
    scene: Scene,
    call: tuple[str, dict[str, JsonValue]],
) -> None:
    async def nothing() -> None:
        pass

    told = await works(scene, call, before=nothing)
    assert ('Queued run' if call is _JOBS else 'FREQ=DAILY') in told
    said, queued = await scene.written()
    assert ('message', 'Fine.') in said
    assert queued == (call is _JOBS)


@pytest.mark.parametrize('call', [_JOBS, _SCHEDULES], ids=lambda call: call[0])
async def test_a_runner_goes_on_for_the_worker_that_took_its_turn_over(
    scene: Scene,
    call: tuple[str, dict[str, JsonValue]],
) -> None:
    told = await works(scene, call, before=scene.take_over)
    assert ('Queued run' if call is _JOBS else 'FREQ=DAILY') in told
    said, queued = await scene.written()
    assert ('run_result', 'Fine.') in said
    assert ('message', 'Fine.') not in said
    assert queued == (call is _JOBS)


@pytest.mark.parametrize('call', [_JOBS, _SCHEDULES], ids=lambda call: call[0])
@pytest.mark.parametrize(
    'lose',
    [Scene.stop, Scene.take_over_and_stop],
    ids=lambda f: f.__name__,
)
async def test_a_runner_writes_nothing_for_a_turn_that_lost_its_run(
    scene: Scene,
    lose: Callable[[Scene], Awaitable[None]],
    call: tuple[str, dict[str, JsonValue]],
) -> None:
    told = await works(scene, call, before=lambda: lose(scene))
    assert 'was stopped' in told
    assert scene.lost is not None
    assert await scene.written() == scene.lost[2]
