"""Ways around the brief guard found by review."""

import json
from collections.abc import Mapping
from typing import override

import pytest
from pydantic import JsonValue

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS, AgentConfig, AgentConfigList, MCPRef
from app.features.agents.entities import TurnScope
from app.features.assets.config import AssetsConfig
from app.features.mcp.bridge import BriefGuard, MCPTool
from app.features.mcp.config import MCPServerConfigList
from app.features.mcp.exceptions import UnknownWorkerToolError
from app.features.mcp.sources import MCPToolSource
from app.features.mcp.worker import WorkerTools
from app.providers.contributions import brief_guards
from lib.mcp import MCPToolInfo
from tests.helpers.logging import make_logger
from tests.unit.app.features.mcp.test_bridge import FakeClient

_BRIEF = 'docs/BRIEF.md'
_MANAGED = 'managed by Huginn'


class Server(FakeClient):
    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        return tuple(
            MCPToolInfo(name=name, description=name, input_schema={'type': 'object'})
            for name in ('put_doc', 'cat', 'ls')
        )


async def _invoke(
    guard: BriefGuard,
    tool: str,
    payload: Mapping[str, JsonValue],
) -> FakeClient:
    client = FakeClient()
    info = MCPToolInfo(name=tool, description=tool, input_schema={})
    await MCPTool(client, 's', info, {}, guard=guard).invoke(json.dumps(payload))
    return client


@pytest.mark.parametrize('path', ['Agents/@/AGENTS.md', 'Agents/AGENTS.md'])
async def test_a_configured_built_in_path_still_binds_unknown_writers(
    path: str,
) -> None:
    guard = BriefGuard.of([path], ['cat'])
    assert not (await _invoke(guard, 'put_doc', {'path': path, 'content': 'x'})).calls


_URLS = {
    'memory': 'https://m.test/mcp',
    'alias': 'HTTPS://M.TEST:443/mcp/',
    'elsewhere': 'https://other.test/mcp',
}


def _guards(
    *sources: Mapping[str, JsonValue],
    urls: Mapping[str, str] = _URLS,
) -> dict[str, BriefGuard]:
    assets = AssetsConfig.model_validate(
        {
            'sources': {
                f's{index}': {'kind': 'mcp', 'brief_path': _BRIEF, **source}
                for index, source in enumerate(sources)
            },
        },
    )
    servers = MCPServerConfigList.model_validate(
        {name: {'transport': 'http', 'url': url} for name, url in urls.items()},
    )
    return brief_guards(assets, servers.root)


def _agent(server: str) -> AgentConfig:
    return AgentConfig(
        description='d',
        instructions='i',
        mcp={server: MCPRef(allow=('put_doc',))},
    )


@pytest.mark.parametrize(
    'url',
    [
        'https://m.test/mcp',
        'HTTPS://M.TEST:443/mcp/',
        'https://m.test./mcp',
        'https://m.test/other/path',
        'https://m.test/mcp?trace=1',
        'https://m.test/mcp/?library=b',
        'https://m.test/mcp#alias',
        'https://someone:secret@m.test/mcp',
        'http://m.test:443/mcp',
    ],
)
async def test_a_server_on_the_same_host_is_guarded_for_turns_and_workers(
    url: str,
) -> None:
    guards = _guards(
        {'server': 'memory', 'read_tool': 'cat'},
        urls={'memory': 'https://m.test/mcp', 'alias': url},
    )
    client = Server()
    source = MCPToolSource(client, logger=make_logger(), guards=guards)
    agent = _agent('alias')
    payload = dict[str, JsonValue]({'path': _BRIEF})

    harvest = await source.collect(
        agent,
        TurnScope(actor='user:1', agent='a', channel='c', chat='1'),
    )
    ((_, tool),) = harvest.tools
    assert _MANAGED in str(await tool.invoke(json.dumps(payload)))

    config = HuginnConfig({AGENTS.key: AgentConfigList({'a': agent})})
    worker = WorkerTools(lambda: (source,), lambda: config)
    origin = RunOrigin(agent='a', actor='user:1', channel='c', chat='1')
    try:
        answer = await worker.call(origin, 'put_doc', payload)
    except UnknownWorkerToolError:
        pytest.fail('the worker should hold the guarded tool')
    assert _MANAGED in str(answer)
    assert not client.calls


@pytest.mark.parametrize(
    'url',
    [
        'https://m.test:8443/mcp',
        'http://m.test/mcp',
        'https://other.test/mcp',
        'https://sub.m.test/mcp',
    ],
)
def test_another_host_or_port_stays_independent(url: str) -> None:
    guards = _guards(
        {'server': 'memory'},
        urls={'memory': 'https://m.test/mcp', 'other': url},
    )
    assert set(guards) == {'memory'}


def test_a_tool_is_a_read_only_when_every_source_on_the_host_reads_with_it() -> None:
    guards = _guards(
        {'server': 'memory', 'read_tool': 'cat', 'list_tool': 'ls'},
        {'server': 'alias', 'read_tool': 'put_doc', 'list_tool': 'ls'},
    )
    assert guards['memory'] == guards['alias']
    assert guards['memory'].reads == {'ls'}


@pytest.mark.parametrize(
    'payload',
    [
        {'body': {'notes': [{'path': _BRIEF, 'content': 'x'}]}},
        {'content': [{'path': _BRIEF}]},
        {'text': {'path': _BRIEF}},
        {'description': {'target': [_BRIEF]}},
    ],
)
async def test_structured_arguments_under_text_keys_are_checked(
    payload: dict[str, JsonValue],
) -> None:
    guard = BriefGuard.of([_BRIEF], [])
    assert not (await _invoke(guard, 'put_docs', payload)).calls


async def test_text_that_only_mentions_the_path_stays_writable() -> None:
    guard = BriefGuard.of([_BRIEF], [])
    payload = dict[str, JsonValue](
        {'path': 'docs/other.md', 'body': _BRIEF, 'content': f'see {_BRIEF}'},
    )
    assert (await _invoke(guard, 'put_doc', payload)).calls


@pytest.mark.parametrize('brief', [_BRIEF, 'BRIEF.md'])
@pytest.mark.parametrize('root', ['.', '/', './', '//'])
@pytest.mark.parametrize('tool', ['delete_tree', 'move', 'delete_memory_note'])
async def test_the_library_root_cannot_be_moved_or_deleted(
    tool: str,
    root: str,
    brief: str,
) -> None:
    guard = BriefGuard.of([brief], [])
    assert not (await _invoke(guard, tool, {'path': root})).calls


@pytest.mark.parametrize('root', ['.', '/'])
async def test_the_built_in_brief_also_holds_the_root(root: str) -> None:
    assert not (await _invoke(BriefGuard(), 'delete_memory_note', {'path': root})).calls


_CONFIG = 'Agents/@/config/permissions.md'


@pytest.mark.parametrize(
    ('tool', 'payload'),
    [
        ('write_memory_note', {'path': _CONFIG}),
        ('write_memory_notes', {'notes': [{'path': _CONFIG, 'content': 'x'}]}),
        ('edit_memory_note', {'path': 'agents/@/CONFIG/./permissions.md'}),
        ('delete_memory_note', {'path': 'Agents/@/config'}),
        ('rename_memory_note', {'path': _CONFIG, 'new_path': 'a.md'}),
        ('rename_memory_note', {'path': 'a.md', 'new_path': _CONFIG}),
        ('update_note_properties', {'path': _CONFIG}),
        ('unknown_writer', {'target': _CONFIG}),
    ],
)
async def test_config_documents_reject_raw_writes(
    tool: str,
    payload: dict[str, JsonValue],
) -> None:
    guards = _guards(
        {'server': 'memory', 'read_tool': 'cat', 'documents': {'permissions': _CONFIG}},
    )
    assert not (await _invoke(guards['alias'], tool, payload)).calls


@pytest.mark.parametrize(
    'folder',
    ['Agents/@/config', 'Agents/@', 'Agents', '.', '/'],
)
async def test_an_unknown_tool_cannot_take_a_folder_holding_a_document(
    folder: str,
) -> None:
    guards = _guards(
        {'server': 'memory', 'read_tool': 'cat', 'documents': {'permissions': _CONFIG}},
    )
    assert not (await _invoke(guards['alias'], 'erase_tree', {'path': folder})).calls
    assert (await _invoke(guards['alias'], 'cat', {'path': folder})).calls


@pytest.mark.parametrize(
    ('others', 'passes'),
    [
        ((), False),
        (({'read_only_tools': ['recall_memory_notes']},), True),
        (({'read_tool': 'recall_memory_notes'},), True),
        (({},), False),
    ],
)
async def test_a_listed_read_only_tool_may_name_a_protected_folder(
    others: tuple[dict[str, JsonValue], ...],
    passes: bool,
) -> None:
    listed = list[JsonValue](['recall_memory_notes'] if others else [])
    first = {
        'server': 'memory',
        'read_tool': 'cat',
        'read_only_tools': listed,
        'brief_path': 'Agents/@/AGENTS.md',
    }
    guards = _guards(first, *({'server': 'alias', **other} for other in others))
    client = await _invoke(
        guards['memory'],
        'recall_memory_notes',
        {'query': 'x', 'path_prefix': 'Agents/@'},
    )
    assert bool(client.calls) == passes


@pytest.mark.parametrize(
    'tool',
    ['put_doc', 'delete_memory_note', 'update_note_properties', 'update_brief'],
)
def test_a_tool_that_writes_cannot_be_listed_as_read_only(tool: str) -> None:
    with pytest.raises(ValueError, match='names tools that write'):
        _guards(
            {
                'server': 'memory',
                'read_tool': 'cat',
                'write_tool': 'put_doc',
                'write_arguments': {
                    'path': 'path',
                    'content': 'content',
                    'expected_version': 'version',
                    'expected_absent': 'absent',
                },
                'read_only_tools': [tool],
            },
        )


_WRITES = {
    'write_tool': 'notes',
    'write_arguments': {
        'path': 'path',
        'content': 'content',
        'expected_version': 'version',
        'expected_absent': 'absent',
    },
}


@pytest.mark.parametrize(
    ('tool', 'sources'),
    [
        ('notes', ({'read_tool': 'notes', **_WRITES},)),
        ('delete_memory_note', ({'read_tool': 'delete_memory_note'},)),
        ('notes', ({'read_tool': 'notes'}, {'read_tool': 'notes', **_WRITES})),
    ],
)
async def test_a_tool_that_writes_is_never_exempt_as_a_read(
    tool: str,
    sources: tuple[dict[str, JsonValue], ...],
) -> None:
    documents = dict[str, JsonValue](permissions=_CONFIG)
    guards = _guards(
        *(
            dict[str, JsonValue](server='memory', documents=documents) | item
            for item in sources
        ),
    )
    assert not (await _invoke(guards['memory'], tool, {'path': _CONFIG})).calls
