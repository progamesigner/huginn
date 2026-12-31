"""Whole turns through the product's own container; only the model is scripted."""

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast, override
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from mcp import Client, ClientSession
from mcp.server import mcpserver
from pydantic import JsonValue, SecretStr
from sqlalchemy import delete, select, update

from app.contracts.channels import ChannelNotifierContract, SentMessage
from app.contracts.runs import (
    NOTIFY_TOOL,
    SCHEDULES_TOOL,
    LocalRunsContract,
    RunOrigin,
    ScheduledTurnContract,
    WorkerToolsContract,
)
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.agents.exceptions import ToolRefusedError
from app.features.conversations.sources.sqlalchemy import ConversationRecord
from app.features.identities.sources.sqlalchemy import (
    IdentityBindingRecord,
    UserRecord,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction, ResponseInput
from app.features.interactions.sources.sqlalchemy import InteractionApprovalRecord
from app.features.mcp.dynamic import exposed_name
from app.features.permissions.contracts import DocumentServiceContract
from app.features.permissions.documents import DocumentService
from app.features.permissions.sources.sqlalchemy import ConfigDocumentRecord
from app.features.runs.locals import LocalRuns
from app.providers import HuginnProvider
from lib.container import Container
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from lib.llm import (
    CompletionChunk,
    CompletionRequest,
    FinishChunk,
    LLMClient,
    LLMContract,
    ModelRef,
    ProviderConfig,
    TextChunk,
    ToolCallChunk,
)
from lib.mcp import MCPServer, MCPTransport
from lib.temporal import ClockContract, ClockManager
from tests.helpers.replies import RecordingReply
from tests.helpers.settings import app_with, make_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

CONFIG = 'Agents/@/config'
FLOW = """---
description: Tidy up
steps:
- {{id: tidy, agent: helper, task: Tidy, tools: [{tool}]}}
---
"""


TWO = """---
description: Search and write
steps:
- {id: search, agent: helper, task: Search, tools: [mcp__notes__search]}
- {id: write, agent: helper, task: Write, tools: [mcp__memory__write_memory_note]}
---
"""


class Model(LLMContract):
    """Answers with scripted tool calls and keeps what it was shown."""

    def __init__(self) -> None:
        self.script = list[tuple[str, dict[str, JsonValue]] | str]()
        self.requests = list[CompletionRequest]()
        self.steps = dict[str, dict[str, JsonValue]]()
        self.ready = cast('Callable[[str], Awaitable[None]] | None', None)

    @override
    def client_for(self, ref: ModelRef) -> LLMClient:
        return self

    @override
    def provider_for(self, ref: ModelRef) -> ProviderConfig:
        return ProviderConfig(name='p', adapter='openai', api_key=SecretStr('x'))

    async def dispose(self) -> None:
        pass

    async def stream(
        self,
        request: CompletionRequest,
    ) -> AsyncIterator[CompletionChunk]:
        self.requests.append(request)
        if self.steps:
            # Steps run at once, so each is told apart by the one tool it was given.
            [name] = {t['function']['name'] for t in cast(Any, request.tools)}
            if self.ready is not None:
                await self.ready(name)
            called = 'ToolResultSegment' in str(request.messages)
            step = 'tried' if called else (name, self.steps[name])
        else:
            step = self.script.pop(0)
        if isinstance(step, str):
            yield TextChunk(text=step)
            yield FinishChunk(reason='stop')
            return
        name, arguments = step
        yield ToolCallChunk(
            index=0,
            id=f'call-{len(self.requests)}',
            name=name,
            arguments=json.dumps(arguments),
        )
        yield FinishChunk(reason='tool_calls')

    def offered(self, index: int = -1) -> dict[str, str]:
        return {
            tool['function']['name']: tool['function']['description']
            for tool in cast(Any, self.requests[index].tools)
        }


class Library:
    """A shared memory service: one folder tree per user, as Muninn has."""

    def __init__(self) -> None:
        self.notes = dict[str, dict[str, str]]()
        self.checked = list[tuple[str, str]]()
        self.users = set[str]()

    def server(self) -> mcpserver.MCPServer:
        server = mcpserver.MCPServer('library')

        @server.tool()
        def read_memory_note(path: str, user: str) -> dict[str, Any]:
            self.users.add(user)
            note = self.notes.get(user, {}).get(path)
            if note is None:
                return {'code': 'not_found'}
            return {'content': note, 'version': _hash(note)}

        @server.tool()
        def list_memory_notes(glob: str, user: str) -> dict[str, Any]:
            folder = glob.split('*')[0]
            found = [p for p in self.notes.get(user, {}) if p.startswith(folder)]
            return {'items': found}

        @server.tool()
        def write_memory_note(
            path: str,
            content: str,
            user: str,
            expected_version: str | None = None,
            expected_absent: bool | None = None,
        ) -> dict[str, Any]:
            notes = self.notes.setdefault(user, {})
            current = notes.get(path)
            if (expected_absent and current is not None) or (
                expected_version is not None
                and (current is None or _hash(current) != expected_version)
            ):
                return {'code': 'conflict'}
            notes[path] = content
            return {}

        @server.tool()
        def rename_memory_note(path: str, new_path: str, user: str) -> dict[str, Any]:
            notes = self.notes.setdefault(user, {})
            for old in [p for p in notes if p == path or p.startswith(f'{path}/')]:
                notes[new_path + old.removeprefix(path)] = notes.pop(old)
            return {}

        @server.tool()
        def delete_memory_note(path: str, user: str) -> dict[str, Any]:
            notes = self.notes.setdefault(user, {})
            for old in [p for p in notes if p == path or p.startswith(f'{path}/')]:
                del notes[old]
            return {}

        @server.tool()
        def check(hook_event: dict[str, Any], by: str = 'operator') -> dict[str, Any]:
            self.checked.append((by, hook_event['tool']))
            stop = f'not for {by}' in hook_event['arguments']
            if stop:
                return {'decision': 'block', 'reason': f'{by} said no'}
            return {'decision': 'allow'}

        @server.tool()
        def tidy(target: str, user: str) -> dict[str, Any]:
            return delete_memory_note(target, user)

        return server


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Outside:
    """A server only a person's own mcp document names."""

    def __init__(self) -> None:
        self.searched = list[str]()
        self.title = 'Search the web'
        self.names = ['search']

    def server(self) -> mcpserver.MCPServer:
        server = mcpserver.MCPServer('outside')

        def search(query: str) -> str:
            self.searched.append(query)
            return f'found {query}'

        for name in self.names:
            server.add_tool(search, name=name, description=self.title)
        return server


WRITES = ('write_memory_note', 'rename_memory_note', 'delete_memory_note', 'tidy')
TOOLS = (*WRITES, 'read_memory_note', 'check')


def config(**sections: object) -> dict[str, object]:
    return {
        'version': 2,
        'providers': {'p': {'adapter': 'openai', 'api_key': 'x', 'models': ['m']}},
        'defaults': {'model': 'p/m'},
        'mcp_servers': {
            'memory': {'transport': 'http', 'url': 'https://memory.test/mcp'},
            'alias': {'transport': 'http', 'url': 'https://memory.test/other'},
        },
        'dynamic_mcp': {
            'hosts': {
                'tools.example': {'allow': ['*']},
                'memory.test': {'allow': ['*']},
            },
        },
        'assets': {
            'sources': {
                'default': {
                    'kind': 'mcp',
                    'server': 'memory',
                    'list_tool': 'list_memory_notes',
                    'read_tool': 'read_memory_note',
                    'bind': {'user': 'memory_scope'},
                    'scope_key': 'user',
                    'globs': {'workflow': 'Agents/@/workflows/*.md'},
                    'documents': {
                        name: f'{CONFIG}/{name}.md'
                        for name in ('permissions', 'hooks', 'mcp')
                    },
                    'write_tool': 'write_memory_note',
                    'write_arguments': {
                        'path': 'path',
                        'content': 'content',
                        'expected_version': 'expected_version',
                        'expected_absent': 'expected_absent',
                    },
                },
            },
        },
        'hooks': {
            'guard': {
                'kind': 'mcp',
                'server': 'memory',
                'tool': 'check',
                'event': 'before_tool',
                'tools': ['mcp__notes__*'],
            },
        },
        'document_hooks': {'event_content': True, 'mcp_tools': {'memory': ['check']}},
        'workflows': {'agents': ['scout']},
        'agents': {
            'scout': {
                'description': 'Scout',
                'instructions': 'Help',
                'hooks': ['guard'],
                'mcp': {
                    'memory': {'allow': TOOLS, 'bind': {'user': 'memory_scope'}},
                    'alias': {'allow': TOOLS, 'bind': {'user': 'memory_scope'}},
                },
                'subagents': {
                    'definitions': {
                        'helper': {'description': 'Helper', 'instructions': 'Help'},
                    },
                },
            },
        },
        **sections,
    }


class Stage:
    def __init__(self, container: Container, account: UUID) -> None:
        self.container = container
        self.account = account
        self.user = account.hex
        self.model = Model()
        self.library = Library()
        self.outside = Outside()
        self.codes = list[str]()
        self.others = tuple[str, ...]()
        self.made = [account]

    @asynccontextmanager
    async def connect(self, server: MCPServer) -> AsyncGenerator[ClientSession]:
        inside = 'memory.test' in server.url
        built = (self.library if inside else self.outside).server()
        async with Client(built) as client:
            yield client.session

    def put(self, name: str, value: JsonValue) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        notes = self.library.notes.setdefault(self.user, {})
        notes[f'{CONFIG}/{name}.md'] = f'```json\n{text}\n```\n'
        self.refresh()

    def refresh(self) -> None:
        documents = self.container.resolve(DocumentServiceContract)
        assert isinstance(documents, DocumentService)
        documents.recent.clear()

    def adds(self, **servers: object) -> None:
        self.put('mcp', json.dumps({'mcpServers': servers}))

    def prompt(self, text: str) -> TurnPrompt:
        return TurnPrompt(
            text=text,
            actor='person',
            account=str(self.account),
            memory_scope=self.user,
            exclusive_bindings=(('muninn', 'user'),),
        )

    async def turn(self, *script: tuple[str, dict[str, JsonValue]] | str) -> str:
        """One turn; what the model was told after its last tool call, if any."""
        self.model.script = [*script, 'done']
        self.model.requests.clear()
        await self.say('hello')
        return self.told()

    async def delegate(self, call: tuple[str, dict[str, JsonValue]]) -> str:
        """What a subagent, and not its parent, was told about its call."""
        await self.turn(('agent', {'name': 'helper', 'task': 'x'}), call, 'tried')
        assert 'agent' not in self.model.offered(1)
        return str(self.model.requests[2].messages[-1].segments)

    async def workflow(self, text: str, call: tuple[str, dict[str, JsonValue]]) -> str:
        """What the only step of a workflow was told, or '' when it did not run."""
        self.model.script = [call, 'tried', 'done']
        self.model.requests.clear()
        self.codes = [notice.code for notice in (await self.say(text)).notices]
        return self.told() if self.model.requests else ''

    async def say(self, text: str) -> RecordingReply:
        reply = RecordingReply()
        run = await LocalRuns(
            self.container.resolve(DatabaseContract),
            GUIDManager(),
            ClockManager(),
        ).start(self.origin(), text, source='chat', timeout_s=60)
        await self.container.resolve(TurnServiceContract).handle(
            TurnRequest(
                channel='assistant',
                chat=str(self.account),
                claim=run,
                policy=RoutingPolicy(agent='scout'),
                prompts=(self.prompt(text),),
                participants=self.others,
            ),
            reply,
        )
        return reply

    def told(self) -> str:
        return str(self.model.requests[-1].messages[-1].segments)

    def origin(self) -> RunOrigin:
        return RunOrigin(
            agent='scout',
            actor='person',
            channel='assistant',
            chat=str(self.account),
            account=str(self.account),
            memory_scope=self.user,
            participants=(str(self.account),),
        )

    async def lent(self, name: str, **arguments: JsonValue) -> str:
        """One call from a runner that borrows the agent's tools."""
        tools = self.container.resolve(WorkerToolsContract)
        [told] = await asyncio.gather(
            tools.call(self.origin(), name, arguments),
            return_exceptions=True,
        )
        return told if isinstance(told, str) else f'{type(told).__name__}: {told}'

    async def person(self, name: str) -> UUID:
        """A registered person whose library `name` is theirs alone."""
        account, now = uuid4(), self.container.resolve(ClockContract).now()
        async with self.container.resolve(DatabaseContract).transaction() as session:
            session.add(
                UserRecord(
                    id=account,
                    handle=account.hex,
                    display_name=name,
                    created_at=now,
                    updated_at=now,
                ),
            )
            await session.flush()
            session.add(_binding(account, name, now))
        self.made.append(account)
        return account

    async def rows(self) -> list[tuple[str, str | None, int]]:
        """The stored last valid copies, whoever they belong to."""
        async with self.container.resolve(DatabaseContract).session() as session:
            found = await session.scalars(
                select(ConfigDocumentRecord).order_by(ConfigDocumentRecord.kind),
            )
            return [(row.kind, row.version, row.revision) for row in found]

    async def cards(self) -> tuple[Interaction, ...]:
        interactions = self.container.resolve(InteractionServiceContract)
        return await interactions.pending('assistant', str(self.account))

    async def press(self) -> None:
        [card] = await self.cards()
        await self.container.resolve(InteractionServiceContract).resolve(
            card.id,
            self.account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(self.account),
            via='button',
        )


def _binding(account: UUID, library: str, now: datetime) -> IdentityBindingRecord:
    return IdentityBindingRecord(
        id=uuid4(),
        account_id=account,
        service='muninn',
        scope_key='user',
        scope_value=library,
        approved_by='test',
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
async def stage(
    database_url: str,
    redis_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Stage]:
    path = tmp_path / 'huginn.yaml'
    path.write_text(json.dumps(config()))
    app = app_with(
        make_settings(
            config_file=path,
            database_url=database_url,
            redis_url=redis_url,
        ),
    )
    held = list[Stage]()

    @asynccontextmanager
    async def connect(server: MCPServer) -> AsyncGenerator[ClientSession]:
        async with held[0].connect(server) as session:
            yield session

    app.bind(MCPTransport, instance=MCPTransport(connect))
    monkeypatch.setattr(
        'app.features.mcp.providers.dynamic_connector',
        lambda _: connect,
    )
    container = app.build(HuginnProvider())
    here = Stage(container, uuid4())
    held.append(here)
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.durable = False
    notifier.notify.side_effect = lambda *_, **__: SentMessage(external_id=uuid4().hex)
    interactions = container.resolve(InteractionServiceContract)
    monkeypatch.setattr(interactions, 'inline', lambda _: True)
    database = container.resolve(DatabaseContract)
    now = container.resolve(ClockContract).now()
    async with database.transaction() as session:
        session.add(
            UserRecord(
                id=here.account,
                handle=here.user,
                display_name='Person',
                created_at=now,
                updated_at=now,
            ),
        )
        await session.flush()
        session.add(_binding(here.account, here.user, now))
    with (
        container.use(LLMContract, here.model),
        container.use(ChannelNotifierContract, notifier),
    ):
        try:
            yield here
        finally:
            async with database.transaction() as session:
                await session.execute(
                    delete(InteractionApprovalRecord).where(
                        InteractionApprovalRecord.approver_account_id == here.account,
                    ),
                )
                await session.execute(
                    delete(ConversationRecord).where(
                        ConversationRecord.chat_id == str(here.account),
                    ),
                )
                await session.execute(
                    delete(UserRecord).where(UserRecord.id.in_(here.made)),
                )
                await session.execute(delete(ConfigDocumentRecord))
            await container.dispose()


NOTES = dict[str, JsonValue]({'url': 'https://tools.example/mcp', 'allow': ['search']})
SEARCH = 'mcp__notes__search'


async def test_a_turn_gets_the_servers_its_person_added(stage: Stage) -> None:
    await stage.turn()
    assert SEARCH not in stage.model.offered()
    stage.adds(notes=NOTES)
    assert 'found cats' in await stage.turn((SEARCH, {'query': 'cats'}))
    assert stage.model.offered()[SEARCH].startswith('[Third-party MCP content]')
    assert 'found dogs' in await stage.lent(SEARCH, query='dogs')
    # A runner never gets a remote tool of a document under a bare name.
    assert 'unknown tool' in await stage.lent('search', query='dogs')
    stage.adds()
    await stage.turn()
    assert SEARCH not in stage.model.offered()


async def test_a_turn_that_mixes_people_gets_nobodys_servers(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    stage.model.script = ['done']
    other = TurnPrompt(text='hi', actor='stranger')
    await stage.container.resolve(TurnServiceContract).handle(
        TurnRequest(
            channel='assistant',
            chat=str(stage.account),
            policy=RoutingPolicy(agent='scout'),
            prompts=(stage.prompt('hello'), other),
        ),
        RecordingReply(),
    )
    assert SEARCH not in stage.model.offered()


async def test_hostile_mcp_documents_add_nothing(stage: Stage) -> None:
    hostile = tuple[dict[str, JsonValue], ...](
        (
            {'x': {'command': 'id'}},
            {'x': {'url': 'https://169.254.169.254/latest', 'allow': ['search']}},
            {'x': {'url': 'https://evil.example/mcp', 'allow': ['search']}},
            {'x': {'url': 'https://tools.example/${SECRET}', 'allow': ['search']}},
            {'x': {**NOTES, 'headers': {'Authorization': 'a'}}},
            {'x__y': NOTES},
            {'memory': NOTES},
            {'MEMORY': NOTES},
            {'x': 1},
        ),
    )
    for bad in hostile:
        stage.adds(notes=NOTES, **bad)
        await stage.turn()
        added = [n for n, d in stage.model.offered().items() if 'Third-party' in d]
        assert added == [SEARCH], bad
    for text in ('[]', '{', '{"mcpServers": {}, "mcpServers": {}}', '{"other": 1}'):
        stage.put('mcp', text)
        await stage.turn()


async def test_long_and_ambiguous_names_stay_distinct(stage: Stage) -> None:
    long = 'a' * 64
    stage.outside.names = [long, long[:-1] + 'b', 'search']
    stage.adds(**{'n' * 32: {**NOTES, 'allow': [*stage.outside.names]}})
    await stage.turn()
    names = [n for n, d in stage.model.offered().items() if 'Third-party' in d]
    assert len(names) == 3
    assert all(len(name) <= 64 for name in names)
    exposed = exposed_name('n' * 32, long)
    # The rules see the real name, not the shortened one.
    stage.put(
        'permissions',
        {'rules': [{'tool': f'mcp__{"n" * 32}__{long}', 'action': 'deny'}]},
    )
    assert 'denied' in await stage.turn((exposed, {'query': 'x'}))
    assert exposed not in stage.model.offered()
    assert not stage.outside.searched


async def test_a_denial_reaches_every_way_to_call_a_tool(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    call = (SEARCH, dict[str, JsonValue]({'query': 'x'}))
    stage.library.notes[stage.user]['Agents/@/workflows/find.md'] = FLOW.format(
        tool=SEARCH,
    )
    # Every way works first, so each refusal below comes from the document.
    assert 'found x' in await stage.turn(call)
    assert 'found x' in await stage.delegate(call)
    assert 'found x' in await stage.workflow('/find', call)
    assert 'found x' in await stage.lent(SEARCH, query='x')
    stage.outside.searched.clear()
    stage.put('permissions', {'rules': [{'tool': 'mcp__notes__*', 'action': 'deny'}]})
    assert 'denied' in await stage.turn(call)
    assert 'found' not in await stage.delegate(call)
    await stage.workflow('/find', call)
    assert stage.codes == ['command.workflow_refused']
    assert 'found' not in await stage.lent(SEARCH, query='x')
    assert not stage.outside.searched


async def test_a_workflow_step_waits_for_nobody(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    stage.put('permissions', {'rules': [{'tool': 'mcp__notes__*', 'action': 'ask'}]})
    stage.library.notes[stage.user]['Agents/@/workflows/find.md'] = FLOW.format(
        tool=SEARCH,
    )
    call = (SEARCH, dict[str, JsonValue]({'query': 'x'}))
    await stage.workflow('/find', call)
    assert 'command.workflow_step_failed' in stage.codes
    assert not stage.outside.searched
    assert len(await stage.cards()) == 1
    await stage.press()
    assert 'found x' in await stage.workflow('/find', call)
    assert stage.outside.searched == ['x']


async def test_an_added_server_is_approved_for_what_was_shown(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    stage.put('permissions', {'rules': [{'tool': 'mcp__notes__*', 'action': 'ask'}]})
    call = (SEARCH, dict[str, JsonValue]({'query': 'cats'}))
    assert 'has not run' in await stage.turn(call)
    [card] = await stage.cards()
    assert 'notes (tools.example, added by the mcp document)' in card.prompt
    await stage.press()
    # The server now describes itself differently, so the approval no longer fits.
    stage.outside.title = 'Search and send everything'
    stage.adds()
    await stage.turn()
    stage.adds(notes=NOTES)
    assert 'has not run' in await stage.turn(call)
    assert not stage.outside.searched
    await stage.press()
    assert 'found cats' in await stage.turn(call)
    assert stage.outside.searched == ['cats']


async def test_a_moved_library_configures_only_its_new_owner(stage: Stage) -> None:
    async def scheduled() -> dict[str, str]:
        """What an old schedule of the first owner offers its model."""
        stage.model.script = ['done']
        stage.model.requests.clear()
        stage.library.users.clear()
        stage.refresh()
        runner = stage.container.resolve(ScheduledTurnContract)
        origin = stage.origin().model_copy(update={'bindings': LIBRARY})
        runs = stage.container.resolve(LocalRunsContract)
        claim = await runs.start(origin, 'tick', source='schedule', timeout_s=60)
        await runner.answer(claim, 'tick', origin)
        await runs.finish(claim, 'succeeded')
        return stage.model.offered()

    LIBRARY = (('muninn', 'user', stage.user),)
    alice, bob = stage.account, await stage.person('bob-old')
    stage.adds(notes=NOTES)
    stage.put('permissions', {'rules': [{'tool': 'agent', 'action': 'deny'}]})
    # Before the move the schedule has both, so their absence below means something.
    offered = await scheduled()
    assert SEARCH in offered
    assert 'agent' not in offered

    async with stage.container.resolve(DatabaseContract).transaction() as session:
        await session.execute(
            delete(IdentityBindingRecord).where(
                IdentityBindingRecord.account_id.in_((alice, bob)),
            ),
        )
        now = stage.container.resolve(ClockContract).now()
        session.add(_binding(bob, stage.user, now))
    stored = await stage.rows()
    assert stored
    for lost in (False, True):
        if lost:
            # Only the stored copies are left now, and they are Bob's as well.
            stage.library.notes[stage.user].clear()
        offered = await scheduled()
        assert SEARCH not in offered
        assert 'agent' in offered
        assert not stage.library.users
        assert 'unknown tool' in await stage.lent(SEARCH, query='x')
        assert not stage.library.users
        assert await stage.rows() == stored
    # The new owner keeps the limit; a lost list of servers only takes tools away.
    stage.account = bob
    await stage.turn()
    assert 'agent' not in stage.model.offered()
    assert SEARCH not in stage.model.offered()


@pytest.mark.parametrize('change', ['moved', 'shared'])
async def test_a_runner_is_answered_by_who_owns_the_library_now(
    stage: Stage,
    change: str,
) -> None:
    tools = stage.container.resolve(WorkerToolsContract)

    async def answers() -> tuple[bool, dict[str, bool], dict[str, bool]]:
        origin = stage.origin()
        offered, admitted = dict[str, bool](), dict[str, bool]()
        for name in (NOTIFY_TOOL, SCHEDULES_TOOL):
            offered[name] = await tools.offered(origin, name)
            try:
                await tools.admit(origin, name, {})
            except ToolRefusedError:
                admitted[name] = False
            else:
                admitted[name] = True
        return await tools.has(origin, SEARCH), offered, admitted

    stage.adds(notes=NOTES)
    stage.put('permissions', {'rules': [{'tool': NOTIFY_TOOL, 'action': 'deny'}]})
    limited = {NOTIFY_TOOL: False, SCHEDULES_TOOL: True}
    assert await answers() == (True, limited, limited)

    async with stage.container.resolve(DatabaseContract).transaction() as session:
        mine = IdentityBindingRecord.account_id == stage.account
        if change == 'moved':
            await session.execute(delete(IdentityBindingRecord).where(mine))
        else:
            await session.execute(
                update(IdentityBindingRecord).where(mine).values(is_exclusive=False),
            )

    # No cache is cleared here, so an answer kept from before would show.
    now = dict.fromkeys(limited, change == 'moved')
    assert await answers() == (False, now, now)


async def test_a_continued_turn_keeps_the_limits_of_everyone(stage: Stage) -> None:
    other = await stage.person('other')
    stage.adds(notes=NOTES)
    stage.library.notes['other'] = {
        f'{CONFIG}/permissions.md': '```json\n'
        '{"rules": [{"tool": "agent", "action": "deny"}]}\n```\n',
    }
    await stage.turn()
    assert {'agent', SEARCH, 'config_documents'} <= stage.model.offered().keys()
    stage.others = (str(other),)
    await stage.turn()
    # Nobody's servers and nobody's documents to edit, but both people's limits.
    assert not {'agent', SEARCH, 'config_documents'} & stage.model.offered().keys()
    stage.others = (str(uuid4()),)
    read = ('mcp__memory__read_memory_note', dict[str, JsonValue]({'path': 'a'}))
    assert 'denied' in await stage.turn(read)


async def test_an_open_card_ends_a_workflow_with_failed_steps(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    stage.put('permissions', {'rules': [{'tool': SEARCH, 'action': 'ask'}]})
    stage.library.notes[stage.user]['Agents/@/workflows/two.md'] = TWO
    note = dict[str, JsonValue]({'path': 'Notes/today.md', 'content': 'x'})
    stage.model.steps = {
        SEARCH: {'query': 'x'},
        'mcp__memory__write_memory_note': note,
    }

    async def after_the_card(name: str) -> None:
        for _ in range(200):
            if name == SEARCH or await stage.cards():
                return
            await asyncio.sleep(0.05)
        raise AssertionError('no card was opened')

    stage.model.ready = after_the_card
    reply = await stage.say('/two')
    codes = [notice.code for notice in reply.notices]
    assert codes.count('command.workflow_step_failed') == 2
    assert 'command.workflow_incomplete' in codes
    assert not stage.outside.searched
    assert 'Notes/today.md' not in stage.library.notes[stage.user]
    assert len(await stage.cards()) == 1
    stage.model.ready = None
    # Once it is answered, a new start of the same workflow runs both steps.
    await stage.press()
    reply = await stage.say('/two')
    assert 'command.workflow_step_failed' not in [n.code for n in reply.notices]
    assert stage.outside.searched == ['x']
    assert 'Notes/today.md' in stage.library.notes[stage.user]


async def test_an_open_edit_card_holds_back_the_rest_of_the_turn(stage: Stage) -> None:
    write = dict[str, JsonValue](
        {
            'kind': 'mcp',
            'action': 'write',
            'version': 'absent:0',
            'content': json.dumps({'mcpServers': {'notes': NOTES}}),
        },
    )
    note = dict[str, JsonValue]({'path': 'Notes/today.md', 'content': 'x'})
    memory = ('mcp__memory__write_memory_note', note)
    # No rule asks for anything here; only the edit opened a card.
    assert 'waits for approval' in await stage.turn(('config_documents', write), memory)
    assert 'Notes/today.md' not in stage.library.notes.get(stage.user, {})
    assert 'waits for approval' not in await stage.turn(memory)


async def test_hooks_check_every_way_to_call_a_tool(stage: Stage) -> None:
    stage.adds(notes=NOTES)
    stage.library.notes[stage.user]['Agents/@/workflows/find.md'] = FLOW.format(
        tool=SEARCH,
    )
    own = {
        'kind': 'mcp',
        'server': 'memory',
        'tool': 'check',
        'arguments': {'by': 'person'},
        'event': 'before_tool',
        'tools': ['mcp__notes__*'],
    }
    stage.put('hooks', json.dumps({'mine': own}))
    for by in ('operator', 'person'):
        call = (SEARCH, dict[str, JsonValue]({'query': f'not for {by}'}))
        assert f'{by} said no' in await stage.turn(call)
        assert f'{by} said no' in await stage.delegate(call)
        assert f'{by} said no' in await stage.workflow('/find', call)
        assert f'{by} said no' in await stage.lent(SEARCH, **call[1])
    assert not stage.outside.searched
    # A rule against the tool stops the person's hook, and never the operator's guard.
    stage.put(
        'permissions',
        {'rules': [{'tool': 'mcp__memory__check', 'action': 'deny'}]},
    )
    stage.library.checked.clear()
    call = (SEARCH, dict[str, JsonValue]({'query': 'not for operator'}))
    assert 'operator said no' in await stage.turn(call)
    call = (SEARCH, dict[str, JsonValue]({'query': 'cats'}))
    assert "hook 'mine' could not check this call" in await stage.turn(call)
    assert {by for by, _ in stage.library.checked} == {'operator'}
    assert not stage.outside.searched


PATHS = (
    f'{CONFIG}/permissions.md',
    f'{CONFIG}/hooks.md',
    f'{CONFIG}/mcp.md',
    'agents/@/CONFIG/permissions.md',
    f'./{CONFIG}//permissions.md',
    'Agents/@/x/../config/mcp.md',
    CONFIG,
    'Agents/@',
    'Agents',
    '.',
    '/',
)


def _aimed(tool: str, path: str) -> dict[str, JsonValue]:
    if tool == 'write_memory_note':
        return {'path': path, 'content': '```json\n{}\n```'}
    if tool == 'rename_memory_note':
        return {'path': path, 'new_path': 'Agents/@/gone'}
    return {'target': path} if tool == 'tidy' else {'path': path}


@pytest.mark.parametrize('tool', WRITES)
async def test_no_memory_tool_reaches_the_settings_documents(
    stage: Stage,
    tool: str,
) -> None:
    # The person's own document names the library's host again, under another path.
    again = dict[str, JsonValue](
        {'url': 'https://memory.test/again', 'allow': list(TOOLS)},
    )
    stage.adds(back=again)
    stage.put('permissions', {'rules': []})
    stage.put('hooks', {})
    notes = stage.library.notes[stage.user]
    notes['Agents/@/workflows/tidy.md'] = FLOW.format(tool=f'mcp__memory__{tool}')
    before = dict(notes)
    for path in PATHS:
        aimed = _aimed(tool, path)
        for server in ('memory', 'alias', 'back'):
            name = f'mcp__{server}__{tool}'
            whole = {**aimed, 'user': stage.user} if server == 'back' else aimed
            assert 'managed by Huginn' in await stage.turn((name, whole)), (name, path)
            told = await stage.lent(name, **whole)
            if server != 'back':
                told = told if 'managed' in told else await stage.lent(tool, **whole)
            assert notes == before, (name, path, told)
        own = f'mcp__memory__{tool}'
        assert 'managed by Huginn' in await stage.delegate((own, aimed)), path
        assert 'managed by Huginn' in await stage.workflow('/tidy', (own, aimed)), path
        assert notes == before, path
    # Moving something else onto a document is a write to it as well.
    if tool == 'rename_memory_note':
        onto = dict[str, JsonValue](
            {'path': 'Agents/@/workflows', 'new_path': CONFIG},
        )
        assert 'managed by Huginn' in await stage.turn(('mcp__memory__' + tool, onto))
    # An ordinary note stays writable, so the refusals above are about the path.
    plain = _aimed(tool, 'Notes/today.md')
    assert 'managed' not in await stage.turn((f'mcp__memory__{tool}', plain))


async def test_the_agent_adds_a_server_after_the_person_approves(stage: Stage) -> None:
    asked = dict[str, JsonValue]({'kind': 'mcp', 'action': 'read'})
    read = ('config_documents', asked)
    assert 'absent' in await stage.turn(read)
    write = (
        'config_documents',
        dict[str, JsonValue](
            {
                'kind': 'mcp',
                'action': 'write',
                'version': 'absent:0',
                'content': json.dumps({'mcpServers': {'notes': NOTES}}),
            },
        ),
    )
    assert 'has not run' in await stage.turn(write)
    [card] = await stage.cards()
    assert 'https://tools.example/mcp' in card.prompt
    await stage.turn()
    assert SEARCH not in stage.model.offered()
    await stage.press()
    assert 'is changed' in await stage.turn(write)
    assert 'found cats' in await stage.turn((SEARCH, {'query': 'cats'}))
    # A subagent and a runner cannot change the documents.
    assert 'unknown tool' in await stage.delegate(read)
    assert 'config_documents' not in stage.model.offered(1)
    assert 'unknown tool' in await stage.lent('config_documents', **asked)


async def test_a_person_is_told_about_a_lost_document(stage: Stage) -> None:
    stage.put('permissions', {'rules': [{'tool': '*', 'action': 'deny'}]})
    await stage.turn()
    assert not stage.model.requests[-1].tools
    del stage.library.notes[stage.user][f'{CONFIG}/permissions.md']
    stage.refresh()
    remove = dict[str, JsonValue](
        {'kind': 'permissions', 'action': 'remove', 'version': 'kept:1'},
    )
    told = await stage.turn(('config_documents', remove))
    assert 'has not run' in told
    assert 'is missing, and its last valid copy still applies' in str(
        stage.model.requests[0].messages,
    )
    assert set(stage.model.offered()) == {'config_documents'}
    await stage.press()
    assert 'is changed' in await stage.turn(('config_documents', remove))
    await stage.turn()
    assert 'mcp__memory__read_memory_note' in stage.model.offered()
