from pathlib import Path

import pytest
from pydantic import HttpUrl

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, AgentConfig, AgentConfigList, MCPRef
from app.features.assets.config import ASSETS
from app.features.assets.services import AssetsService
from app.features.hooks.config import HOOKS
from app.features.hooks.sources.configured import ConfiguredHookSource
from app.features.mcp.sources import MCPToolSource
from app.features.mcp.worker import WorkerTools
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.replies import RecordingReply
from tests.unit.app.core.config.test_vars import legacy_roles, load, upgrade_config
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.agents.test_turn_handler import (
    FakeStore,
    configured_handler,
)
from tests.unit.app.features.assets.test_assets_service import Memory as AssetMemory
from tests.unit.app.features.hooks.test_hooks import (
    HTTP,
    Memory,
    memory_hook,
    scope,
    source,
)
from tests.unit.app.features.mcp.test_sources import (
    FakeClient,
    _info,
    _recalling,
    _turn,
)


async def test_hook_cache_isolates_vars_even_for_the_same_identity() -> None:
    memory = Memory()
    hook = memory_hook().model_copy(
        update={'bind': {'agent': 'vars.agent', 'user': 'handle'}},
    )
    hooks = source(hook, memory)
    values = []
    for role in ('research', 'planning', 'research'):
        agent = AgentConfig(description=role, vars={'agent': role}, hooks=('context',))
        bound_scope = scope().model_copy(update={'vars': agent.vars})
        values.append((await hooks.collect(agent, bound_scope)).content)
    assert values == [
        'context:research:alice',
        'context:planning:alice',
        'context:research:alice',
    ]
    assert [call['agent'] for call in memory.calls] == ['research', 'planning']


async def test_loaded_asset_and_hook_bindings_are_isolated_per_agent(
    tmp_path: Path,
) -> None:
    config = load(tmp_path, upgrade_config(legacy_roles()))
    settings = config.section(ASSETS)
    memory = AssetMemory()
    assets = AssetsService(settings, memory, FakeClock(), logger=make_logger())
    hooks_memory = Memory()
    hook_configs = {
        name: hook.model_copy(
            update={'server': 'memory', 'tool': 'load_session_context'},
        )
        for name, hook in config.section(HOOKS).root.items()
    }
    hooks = ConfiguredHookSource(
        hook_configs,
        hooks_memory,
        HTTP(),
        FakeClock(),
        logger=make_logger(),
    )
    for name in ('a', 'b', 'a'):
        agent = config.section(AGENTS).root[name]
        bound_scope = scope().model_copy(update={'vars': agent.vars})
        source_name = agent.skills.source or 'default'
        binding = settings.binding(source_name, bound_scope)
        assert binding is not None
        await assets.inventory(source_name, 'command', binding)
        await hooks.collect(agent, bound_scope)
    calls = [
        call['agent']
        for tool, call in memory.calls
        if tool == 'list_memory_notes' and 'cursor' not in call
    ]
    assert calls == ['a', 'b']
    assert [call['agent'] for call in hooks_memory.calls] == ['a', 'b']


async def test_worker_lends_mcp_using_the_originating_agents_vars() -> None:
    client = FakeClient({'memory': (_info('recall'),)})
    agents = {
        name: AgentConfig(
            description=name,
            vars={'agent': name},
            mcp={'memory': MCPRef(allow=('recall',), bind={'agent': 'vars.agent'})},
        )
        for name in ('a', 'b')
    }
    config = HuginnConfig({AGENTS.key: AgentConfigList(agents)})
    source = MCPToolSource(client, logger=make_logger())
    worker = WorkerTools(lambda: (source,), lambda: config)
    for name in ('a', 'b', 'a'):
        await worker.call(
            RunOrigin(agent=name, actor='user:1', channel='test', chat='1'),
            'recall',
            {},
        )
    assert [args['agent'] for _, _, args in client.calls] == ['a', 'b', 'a']


async def test_turn_handler_supplies_agent_vars_to_tool_sources() -> None:
    client = FakeClient({'memory': (_info('recall'),)})
    handler = configured_handler(
        FakeLLM(_recalling()),
        FakeStore(),
        MCPToolSource(client, logger=make_logger()),
        vars={'agent': 'research'},
        mcp={'memory': MCPRef(allow=('recall',), bind={'agent': 'vars.agent'})},
    )
    await handler.handle(_turn('account', 'alice'), RecordingReply())
    assert client.calls[0][2]['agent'] == 'research'


async def test_http_and_shell_hooks_accept_scalar_vars() -> None:
    import sys

    from app.features.hooks.config import HTTPHookConfig, ShellHookConfig

    http = HTTP()
    http_hooks = source(
        HTTPHookConfig(
            kind='http',
            url=HttpUrl('https://hook.test'),
            bind={'count': 'vars.count'},
        ),
        http=http,
    )
    agent = AgentConfig(description='test', hooks=('context',), vars={'count': 0})
    bound_scope = scope().model_copy(update={'vars': agent.vars})
    await http_hooks.collect(agent, bound_scope)
    assert http.requests[0].url.params['count'] == '0'
    shell_hooks = source(
        ShellHookConfig(
            kind='shell',
            command=(
                sys.executable,
                '-c',
                'import os; print(os.environ["HUGINN_HOOK_COUNT"])',
            ),
            bind={'count': 'vars.count'},
        ),
    )
    assert (await shell_hooks.collect(agent, bound_scope)).content == '0\n'


async def test_tool_ref_resolves_vars_and_overrides_model_arguments() -> None:
    from app.features.agents.config import ToolRef
    from app.features.tools.config import TOOLS, ToolConfig, ToolConfigList
    from app.features.tools.registry import ToolKind, ToolRegistry
    from app.features.tools.sources import ConfiguredToolSource
    from tests.unit.app.features.agents.test_agent_runner import EchoTool

    agent = AgentConfig(
        description='test',
        vars={'text': 'trusted value'},
        tools=(ToolRef(name='echo', bind={'text': 'vars.text'}),),
    )
    config = HuginnConfig(
        {TOOLS.key: ToolConfigList({'echo': ToolConfig(kind='echo')})},
    )
    source = ConfiguredToolSource(
        config,
        ToolRegistry((ToolKind(EchoTool),)),
        logger=make_logger(),
    )
    harvest = await source.collect(
        agent,
        scope().model_copy(update={'vars': agent.vars}),
    )
    assert await harvest.tools[0][1].invoke('{"text":"untrusted"}') == 'trusted value'


async def test_subagent_retains_originating_vars() -> None:
    from collections.abc import AsyncIterator
    from typing import override

    from app.features.agents.contracts import SubagentDefinition
    from app.features.agents.execution import current_execution
    from app.features.agents.services import SubagentRunner
    from lib.llm import CompletionChunk, CompletionRequest, TextChunk
    from tests.unit.app.features.subagents.test_subagents import Models, context

    class Child(FakeLLM):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            current = current_execution()
            assert current is not None
            assert current.scope.vars == {'agent': 'parent-role'}
            assert current.scope.agent == 'parent'
            async for chunk in super().stream(request):
                yield chunk

    parent = context()
    parent.scope = parent.scope.model_copy(update={'vars': {'agent': 'parent-role'}})
    llm = Child([[TextChunk(text='done')]])
    runner = SubagentRunner(Models(llm), FakeClock(), logger=make_logger())
    await runner.execute(
        SubagentDefinition(name='review', source='config', instructions='Help'),
        'Review',
        parent,
    )


@pytest.mark.parametrize(
    ('original', 'inherited'),
    [
        (1, 1.0),
        (0.0, -0.0),
        (1e3, 1000.0),
        (2**100 + 1, 2**100),
        (2**100 + 1, float(2**100 + 1)),
        (float('nan'), float('nan')),
        (float('inf'), float('inf')),
        (float('-inf'), float('-inf')),
    ],
)
async def test_multi_inheritance_hoisting_keeps_http_binding_serialization(
    tmp_path: Path,
    original: object,
    inherited: object,
) -> None:
    import math
    from copy import deepcopy

    from app.core.config.exceptions import ConfigError
    from app.core.config.upgrade_oracle import compare_projections, project_current
    from app.core.config.variables import consolidate_variables
    from tests.unit.app.core.config.test_compression import registry
    from tests.unit.app.core.config.test_mcp_defaults import current_document

    data = current_document()
    data['presets'] = {'base': {}, 'other': {'vars': {'count': inherited}}}
    data['hooks'] = {
        'context': {
            'kind': 'http',
            'url': 'https://hook.test',
            'bind': {'count': 'vars.count'},
        },
    }
    for name in ('a', 'b'):
        data['agents'][name].update(
            extends=['base', 'other'] if name == 'a' else 'base',
            vars={'count': original},
            hooks=['context'],
        )
    if any(
        isinstance(value, float) and not math.isfinite(value)
        for value in (original, inherited)
    ):
        with pytest.raises(ConfigError, match='non-finite'):
            load(tmp_path, data)
        return
    consolidated = consolidate_variables(data)
    http = HTTP()
    for document in (data, consolidated):
        config = load(tmp_path, document)
        agent = config.section(AGENTS).root['a']
        hooks = ConfiguredHookSource(
            config.section(HOOKS).root,
            Memory(),
            http,
            FakeClock(),
            logger=make_logger(),
        )
        await hooks.collect(
            agent,
            scope(agent='a').model_copy(update={'vars': agent.vars}),
        )
    assert [request.url.params['count'] for request in http.requests] == [
        str(original),
        str(original),
    ]
    compare_projections(
        project_current(data, registry=registry()),
        project_current(consolidated, registry=registry()),
    )
    bad = deepcopy(data)
    bad['presets']['base']['vars'] = {'count': original}
    for agent in bad['agents'].values():
        del agent['vars']
    if type(original) is type(inherited) and str(original) == str(inherited):
        compare_projections(
            project_current(data, registry=registry()),
            project_current(bad, registry=registry()),
        )
    else:
        with pytest.raises(ConfigError, match=r'agents.a.hooks.*count'):
            compare_projections(
                project_current(data, registry=registry()),
                project_current(bad, registry=registry()),
            )
