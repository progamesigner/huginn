from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.contracts.runs import DelegatedTurn
from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig
from app.core.exceptions import ForbiddenAgentError
from app.features.agents.config import AgentConfig, AgentConfigList, ToolRef
from app.features.agents.contracts import ToolSourceRegistry
from app.features.agents.entities import TurnScope
from app.features.mcp.sources import MCPToolSource
from app.features.messages.conversation_http import validate_group_agents
from app.features.tools.config import ToolConfig, ToolConfigList
from app.features.tools.registry import ToolKind, ToolRegistry
from app.features.tools.sources import ConfiguredToolSource
from lib.llm import FinishChunk, ToolCallChunk
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.features.mcp.test_sources import FakeClient, _info

from .test_agent_runner import EchoTool
from .test_group_turn import discussion, question
from .test_turn_handler import FakeSource

RUNNER = {'executor': 'shared/test/public'}


def speaker(**group: object) -> AgentConfig:
    return AgentConfig.model_validate(
        {
            'description': 'speaker',
            'instructions': 'review carefully',
            'use': ('openai/review-model',),
            'group': group,
        },
    )


@pytest.mark.parametrize(
    'group',
    [
        {'runner': RUNNER, 'tools': ('fetch',)},
        {'mcp': {'catalog': ()}},
        {'tools': ({'name': 'fetch', 'bind': {'user': 'handle'}},)},
    ],
)
def test_no_implicit_group_grants(group: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        speaker(**group)


async def test_http_rejects_private_roster_and_telegram_withholds_private_tools() -> (
    None
):
    handler, model = discussion(['a', 'b', 'c'])
    editor = AgentConfig(
        description='private',
        instructions='Answer.',
        use=('openai/review-model',),
        tools=(ToolRef(name='fetch'),),
    )
    handler.router.agents = {**handler.router.agents, 'editor': editor}
    config = HuginnConfig({'agents': AgentConfigList(handler.router.agents)})
    with pytest.raises(ForbiddenAgentError):
        validate_group_agents(config, question().discussion)
    await handler.handle(question(), RecordingReply())
    assert len(model.requests) == 3
    assert all(not req.tools for req in model.requests)


class Fetch(EchoTool):
    name = 'fetch'


async def test_only_shared_tools_and_mcp_get_a_clean_scope() -> None:
    handler, model = discussion(['proposal', 'feedback', 'summary'])
    editor = speaker(
        tools=('lookup',),
        mcp={'catalog': ('search',)},
    )
    handler.router.agents = {**handler.router.agents, 'editor': editor}
    scopes = list[TurnScope]()
    client = FakeClient({'catalog': (_info('search'), _info('private'))})
    config = HuginnConfig(
        {
            'agents': AgentConfigList(handler.router.agents),
            'tools': ToolConfigList({'lookup': ToolConfig(kind='fetch')}),
        },
    )
    validate_group_agents(config, question().discussion)
    registry = ToolRegistry(
        [ToolKind(Fetch, builder=lambda _, scope: scopes.append(scope) or Fetch())],
    )
    handler.sources = ToolSourceRegistry(
        lambda: (
            FakeSource('private'),
            ConfiguredToolSource(config, registry, logger=make_logger()),
            MCPToolSource(client, logger=make_logger()),
        ),
    )
    for name in ('mcp__catalog__search', 'lookup'):
        model.responses.insert(
            1,
            [
                ToolCallChunk(
                    index=0,
                    id=name,
                    name=name,
                    arguments='{"text":"result"}',
                ),
                FinishChunk(reason='tool_calls'),
            ],
        )
    prompt = (
        question()
        .prompts[0]
        .model_copy(
            update={
                'account': 'personal',
                'memory_scope': 'secret',
                'bindings': (('a', 'b', 'c'),),
            },
        )
    )
    await handler.handle(
        question().model_copy(update={'prompts': (prompt,)}),
        RecordingReply(),
    )
    assert scopes == [
        TurnScope(agent='editor', actor='group', channel='room', chat='42'),
    ]
    assert client.calls == [('catalog', 'search', {'text': 'result'})]
    assert len(model.requests[1].tools) == 2
    assert all(not req.retry for req in model.requests)
    assert 'result' in str(model.requests[2].messages)
    assert 'result' not in str(model.requests[-1].messages)


async def test_group_runner_receives_visible_prompt_without_personal_origin() -> None:
    handler, model = discussion(['proposal', 'summary'])
    editor = speaker(runner=RUNNER)
    handler.router.agents = {**handler.router.agents, 'editor': editor}
    delegate = AsyncMock()
    delegate.run.return_value = DelegatedTurn(text='feedback')
    handler.delegate = delegate
    await handler.handle(question(), RecordingReply())
    delegate.run.assert_awaited_once()
    origin, executors, prompt = delegate.run.await_args.args
    options = delegate.run.await_args.kwargs
    assert origin.discussion
    assert origin.actor == 'group'
    assert origin.account is None
    assert len(executors) == 1
    assert executors[0].executor == RUNNER['executor']
    assert options['isolated']
    assert options['group']
    assert not options['resume']
    assert not options.get('files')
    assert not options.get('guidance')
    assert 'review carefully' in options['instructions']
    assert 'Round 1' in options['instructions']
    assert 'proposal' in prompt
    assert 'What is the plan?' in prompt
    assert 'feedback' in str(model.requests[-1].messages)


@pytest.mark.parametrize('reason', ['budget', 'denied', 'unlisted', 'truncated'])
async def test_rejected_calls_never_reach_mcp(reason: str) -> None:
    handler, model = discussion(['proposal', 'feedback', 'summary'])
    editor = speaker(mcp={'catalog': ('search',)})
    if reason == 'budget':
        editor = editor.model_copy(update={'max_iterations': 1})
    handler.router.agents = {**handler.router.agents, 'editor': editor}
    client = FakeClient({'catalog': (_info('search'), _info('private'))})
    handler.sources = ToolSourceRegistry(
        lambda: (MCPToolSource(client, logger=make_logger()),),
    )
    name = 'mcp__catalog__private' if reason == 'unlisted' else 'mcp__catalog__search'
    request = question()
    if reason == 'denied':
        request = request.model_copy(update={'denied_tools': frozenset({name})})
    model.responses.insert(
        1,
        [
            ToolCallChunk(index=0, id='1', name=name, arguments='{}'),
            FinishChunk(reason='length' if reason == 'truncated' else 'tool_calls'),
        ],
    )
    with pytest.raises(RuntimeError, match='Discussion interrupted'):
        await handler.handle(request, RecordingReply())
    assert not client.calls
    assert len(model.requests) == 2


@pytest.mark.parametrize(
    'setting',
    [
        'tools: [private]',
        'mcp: {catalog: [private]}',
        'mcp: {personal: [read]}',
        'runner: {executor: unknown/test/public}',
        None,
    ],
)
def test_load_only_configured_shared_capabilities(
    tmp_path: Path,
    setting: str | None,
) -> None:
    path = tmp_path / 'example.yaml'
    path.write_text(f"""
version: 2
providers:
  demo: {{adapter: openai, api_key: example}}
defaults: {{model: demo/model}}
tools:
  lookup: {{kind: fetch}}
  private: {{kind: tasks}}
mcp_servers:
  catalog: {{transport: http, url: https://catalog.example.com, allow: [search]}}
  personal: {{transport: http, url: https://personal.example.com, auth: example}}
runners:
  board: {{token: example}}
agents:
  author:
    description: Writes
    instructions: Write an answer.
    group: {{{setting or 'tools: [lookup], mcp: {catalog: [search]}'}}}
  editor:
    description: Reviews
    instructions: Review the answer.
    group: {{runner: {{executor: board/test/public}}}}
""")
    sections = registry()
    if setting:
        with pytest.raises(ConfigError, match='group'):
            load_config(path, sections, {})
    else:
        validate_group_agents(load_config(path, sections, {}), ('author', 'editor'))
