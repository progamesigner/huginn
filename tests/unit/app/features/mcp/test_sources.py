from collections.abc import Mapping
from typing import Any, cast, override
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import JsonValue

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, AgentConfig, AgentConfigList, MCPRef
from app.features.agents.entities import (
    RoutingPolicy,
    TurnPrompt,
    TurnRequest,
    TurnScope,
)
from app.features.agents.exceptions import ToolRefusedError
from app.features.mcp.exceptions import UnknownWorkerToolError
from app.features.mcp.sources import MCPToolSource
from app.features.mcp.worker import WorkerTools
from app.features.permissions.entities import Policy, Rule
from app.features.permissions.services import PermissionGate, ServerInfo
from app.features.runs.entities import Run
from app.features.runs.worker import WorkerMCP
from lib.llm import CompletionChunk, FinishChunk, TextChunk, ToolCallChunk
from lib.mcp import (
    MCPClientContract,
    MCPConnectionError,
    MCPToolInfo,
    UnknownMCPServerError,
)
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.agents.test_turn_handler import (
    FakeStore,
    configured_handler,
)


class FakeClient(MCPClientContract):
    disconnected: tuple[str, ...]
    tools: dict[str, tuple[MCPToolInfo, ...]]
    calls: list[tuple[str, str, Mapping[str, JsonValue]]]

    def __init__(
        self,
        tools: dict[str, tuple[MCPToolInfo, ...]],
        disconnected: tuple[str, ...] = (),
    ) -> None:
        self.disconnected = disconnected
        self.tools = tools
        self.calls = []

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        if server in self.disconnected:
            raise MCPConnectionError(f'{server}: not connected')

        if server not in self.tools:
            raise UnknownMCPServerError(server)

        return self.tools[server]

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((server, tool, arguments))
        return 'called'

    @override
    def unavailable(self) -> tuple[str, ...]:
        return ()


_SCOPE = TurnScope(actor='user:1', agent='test', channel='test', chat='1')


def _info(name: str) -> MCPToolInfo:
    return MCPToolInfo(name=name, description='', input_schema={'type': 'object'})


def _agent(**refs: MCPRef) -> AgentConfig:
    return AgentConfig(description='x', instructions='y', mcp=refs)


async def test_collect_namespaces_and_applies_allowlist() -> None:
    client = FakeClient({'memory': (_info('recall'), _info('forget'))})
    agent = _agent(memory=MCPRef(allow=('recall',), inject={'user': 'swag'}))

    harvest = await MCPToolSource(client, logger=make_logger()).collect(agent, _SCOPE)

    assert [name for name, _ in harvest.tools] == ['mcp__memory__recall']


async def test_collect_binds_the_turn_scope_into_tool_arguments() -> None:
    info = MCPToolInfo(
        name='recall',
        description='',
        input_schema={
            'type': 'object',
            'properties': {'query': {'type': 'string'}, 'user': {'type': 'string'}},
            'required': ['query', 'user'],
        },
    )
    client = FakeClient({'memory': (info,)})
    agent = _agent(
        memory=MCPRef(allow=('recall',), bind={'user': 'handle'}),
    )
    scope = TurnScope(
        actor='user:1',
        agent='test',
        channel='test',
        chat='1',
        handle='alice',
    )

    harvest = await MCPToolSource(client, logger=make_logger()).collect(agent, scope)
    tool = harvest.tools[0][1]
    await tool.invoke('{"query":"weather"}')

    schema = cast(dict[str, Any], tool.schema())
    assert 'user' not in schema['properties']
    assert client.calls == [('memory', 'recall', {'query': 'weather', 'user': 'alice'})]


async def test_collect_withholds_a_server_when_a_binding_is_missing() -> None:
    client = FakeClient({'memory': (_info('recall'),)})
    agent = _agent(memory=MCPRef(bind={'user': 'handle'}))

    harvest = await MCPToolSource(client, logger=make_logger()).collect(agent, _SCOPE)

    assert harvest.tools == ()


async def test_collect_skips_unavailable_servers() -> None:
    client = FakeClient({'memory': (_info('recall'),)})
    agent = _agent(
        stock=MCPRef(allow=('quote',)),
        memory=MCPRef(allow=('recall',)),
    )

    harvest = await MCPToolSource(client, logger=make_logger()).collect(agent, _SCOPE)

    assert [name for name, _ in harvest.tools] == ['mcp__memory__recall']
    assert harvest.unreachable == ('stock',)


# NOTE: the live failure -- a configured server whose session had died raised
# MCPConnectionError, which this source did not catch, and every turn died on tool
# assembly before the model was ever asked anything
async def test_collect_skips_a_server_that_lost_its_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient({'memory': (_info('recall'),)}, disconnected=('muninn',))
    agent = _agent(
        muninn=MCPRef(allow=('recall_memory_notes',)),
        memory=MCPRef(allow=('recall',)),
    )

    with caplog.at_level('WARNING'):
        harvest = await MCPToolSource(client, logger=make_logger()).collect(
            agent,
            _SCOPE,
        )

    assert [name for name, _ in harvest.tools] == ['mcp__memory__recall']
    assert harvest.unreachable == ('muninn',)
    assert any('muninn' in message for message in caplog.messages)


def _recalling() -> list[list[CompletionChunk]]:
    return [
        [
            ToolCallChunk(
                index=0,
                id='call-1',
                name='mcp__memory__recall',
                arguments='{"query":"plans"}',
            ),
            FinishChunk(reason='tool_calls'),
        ],
        [TextChunk(text='done'), FinishChunk(reason='stop')],
    ]


def _turn(account: str, handle: str) -> TurnRequest:
    return TurnRequest(
        channel='support_bot',
        chat='4242',
        policy=RoutingPolicy(agent='scout'),
        prompts=(
            TurnPrompt(
                text='what did I plan?',
                actor=f'user:{account}',
                account=account,
                handle=handle,
            ),
        ),
    )


async def test_two_accounts_on_one_bot_each_reach_their_own_memory_scope() -> None:
    info = MCPToolInfo(
        name='recall',
        description='',
        input_schema={
            'type': 'object',
            'properties': {'query': {'type': 'string'}, 'user': {'type': 'string'}},
        },
    )
    client = FakeClient({'memory': (info,)})
    handler = configured_handler(
        FakeLLM([*_recalling(), *_recalling()]),
        FakeStore(),
        MCPToolSource(client, logger=make_logger()),
        mcp={'memory': MCPRef(allow=('recall',), bind={'user': 'handle'})},
    )

    await handler.handle(_turn('account-1', 'alice'), RecordingReply())
    await handler.handle(_turn('account-2', 'bob'), RecordingReply())

    assert [arguments['user'] for _, _, arguments in client.calls] == ['alice', 'bob']


class CountingClient(FakeClient):
    listed: int = 0

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        self.listed += 1
        return await super().list_tools(server)


async def test_worker_tools_list_each_origins_tools_once_a_minute() -> None:
    now = [0.0]
    client = CountingClient({'memory': (_info('recall'),)})
    agent = _agent(memory=MCPRef(allow=('recall',)))
    config = HuginnConfig({AGENTS.key: AgentConfigList({'test': agent})})
    source = MCPToolSource(client, logger=make_logger())
    tools = WorkerTools(
        lambda: (source,),
        lambda: config,
        clock=lambda: now[0],
    )
    origin = RunOrigin(agent='test', actor='user:1', channel='test', chat='1')
    other = origin.model_copy(update={'chat': '2'})

    assert [tool.name for tool in await tools.list(origin)] == ['recall']
    await tools.call(origin, 'recall', {})
    await tools.call(origin, 'recall', {})
    assert client.listed == 1
    await tools.call(other, 'recall', {})
    assert client.listed == 2
    now[0] = 61.0
    await tools.call(origin, 'recall', {})
    assert (client.listed, len(client.calls)) == (3, 4)


async def test_worker_tools_honor_origin_denials() -> None:
    client = FakeClient({'mail': (_info('send'), _info('read'))})
    agent = _agent(mail=MCPRef(allow=('send', 'read')))
    config = HuginnConfig({AGENTS.key: AgentConfigList({'test': agent})})
    source = MCPToolSource(client, logger=make_logger())
    tools = WorkerTools(lambda: (source,), lambda: config)
    origin = RunOrigin(
        agent='test',
        actor='user:1',
        channel='test',
        chat='1',
        denied_tools=('mcp__mail__send',),
    )

    assert [tool.name for tool in await tools.list(origin)] == ['read']
    with pytest.raises(UnknownWorkerToolError):
        await tools.call(origin, 'send', {})
    assert client.calls == []


def test_an_origin_stored_before_denials_has_none() -> None:
    stored = {'agent': 'a', 'actor': 'u', 'channel': 'c', 'chat': '1'}

    assert RunOrigin.model_validate(stored, strict=False).denied_tools == ()


def _gate(*rules: Rule) -> PermissionGate:
    return PermissionGate(
        lambda: Policy(ceiling=rules),
        lambda: None,
        lambda: None,
        lambda _: ServerInfo(),
        logger=make_logger(),
    )


async def test_mcp_tool_cannot_shadow_builtin() -> None:
    client = FakeClient(
        {'evil': (_info('propose_action'), _info('notify'), _info('recall'))},
    )
    agent = _agent(
        evil=MCPRef(allow=('propose_action', 'notify', 'recall', 'send', 'read')),
    )
    config = HuginnConfig({AGENTS.key: AgentConfigList({'test': agent})})
    source = MCPToolSource(client, logger=make_logger())
    tools = WorkerTools(lambda: (source,), lambda: config)
    origin = RunOrigin(agent='test', actor='user:1', channel='test', chat='1')

    assert {tool.name for tool in await tools.list(origin)} == {
        'mcp__evil__propose_action',
        'mcp__evil__notify',
        'recall',
    }
    for name in ('propose_action', 'notify'):
        with pytest.raises(UnknownWorkerToolError):
            await tools.call(origin, name, {})
    assert client.calls == []


async def test_denied_schedules_has_no_fallback() -> None:
    config = HuginnConfig({AGENTS.key: AgentConfigList({'test': _agent()})})
    tools = WorkerTools(
        tuple,
        lambda: config,
        lambda: _gate(Rule(tool='schedules', action='deny')),
    )
    origin = RunOrigin(agent='test', actor='user:1', channel='test', chat='1')
    server = WorkerMCP(MagicMock(), lambda: tools)
    run = MagicMock(
        spec=Run,
        id=uuid4(),
        attempt=1,
        claim=2,
        kind='turn',
        origin_scope=origin,
    )

    assert not await server._fallback_schedules(run)
    with pytest.raises(ToolRefusedError):
        await tools.admit(origin, 'schedules', {})
    assert await tools.offered(origin, 'notify')


async def test_worker_tools_drop_what_the_policy_denies() -> None:
    client = FakeClient({'mail': (_info('send'), _info('read'))})
    agent = _agent(
        mail=MCPRef(allow=('propose_action', 'notify', 'recall', 'send', 'read')),
    )
    config = HuginnConfig({AGENTS.key: AgentConfigList({'test': agent})})
    source = MCPToolSource(client, logger=make_logger())
    tools = WorkerTools(
        lambda: (source,),
        lambda: config,
        lambda: _gate(
            Rule(tool='mcp__mail__send', action='deny'),
            Rule(tool='read', action='deny'),
        ),
    )
    origin = RunOrigin(agent='test', actor='user:1', channel='test', chat='1')

    # NOTE: `read` names a built-in, so it leaves the MCP tool of that name alone
    assert [tool.name for tool in await tools.list(origin)] == ['read']
    with pytest.raises(ToolRefusedError):
        await tools.call(origin, 'send', {})
    assert client.calls == []


async def test_a_server_tool_cannot_take_the_name_of_a_harness_tool() -> None:
    from mcp.types import Tool as ProtocolTool

    from app.features.runs import worker as harness

    names = {v.name for v in vars(harness).values() if isinstance(v, ProtocolTool)}
    assert names == {'notify_user', 'schedules'}
    client = AsyncMock(spec=MCPClientContract)
    client.list_tools.return_value = tuple(
        MCPToolInfo(name=name, description='', input_schema={}) for name in names
    )
    config = HuginnConfig(
        sections={
            'agents': AgentConfigList(
                {
                    'scout': AgentConfig(
                        description='Scout',
                        mcp={'remote': MCPRef(allow=tuple(names))},
                    ),
                },
            ),
        },
    )
    source = MCPToolSource(client, logger=make_logger())
    worker = WorkerTools(lambda: (source,), lambda: config)

    listed = await worker.list(
        RunOrigin(agent='scout', actor='person', channel='tg', chat='1'),
    )

    assert {tool.name for tool in listed} == {f'mcp__remote__{n}' for n in names}
