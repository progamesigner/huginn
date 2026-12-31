"""kind: mcp is generic: Muninn is one configuration of it."""

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, override

import pytest
from pydantic import HttpUrl, JsonValue, ValidationError

from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig
from app.core.config.upgrade import verify_equivalence
from app.features.agents.config import AgentConfig, BriefConfig
from app.features.agents.contracts import ExecutionContext
from app.features.agents.entities import TurnBudget, TurnPrompt, TurnScope
from app.features.agents.execution import execution
from app.features.assets.config import (
    ASSETS,
    AssetsConfig,
    MCPAssetSourceConfig,
)
from app.features.assets.services import AssetsService
from app.features.briefs.tools import BriefToolSource, UpdateBriefParams
from app.features.mcp.bridge import MCPTool
from app.features.mcp.config import MCPServerConfig
from app.features.skills.config import SKILLS
from app.providers.contributions import brief_guards
from lib.llm import ModelRef
from lib.mcp import MCPToolInfo
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.muninn import GLOBS, SKILL_SOURCE
from tests.helpers.muninn import SOURCE as MUNINN
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_upgrade import upgrade_config
from tests.unit.app.features.assets.test_default_paths import _matching
from tests.unit.app.features.mcp.test_bridge import FakeClient

_OTHER = {
    'kind': 'mcp',
    'server': 'memory',
    'list_tool': 'ls_docs',
    'read_tool': 'cat_doc',
    'globs': {
        'skill': 'lib/skills/*/SKILL.md',
        'command': 'lib/cmd/*.md',
        'subagent': 'lib/sub/*/PROMPT.md',
    },
    'brief_path': 'docs/BRIEF.md',
}
_SCOPE = TurnScope(agent='a', actor='u', channel='c', chat='1', handle='h')


class Server(FakeClient):
    def __init__(self, source: Mapping[str, Any]) -> None:
        super().__init__()
        self.source = source
        root = 'lib' if source['server'] == 'other' else 'Agents/@'
        sub = ('cmd', 'sub') if root == 'lib' else ('commands', 'agents')
        self.brief = 'docs/BRIEF.md' if root == 'lib' else 'Agents/@/AGENTS.md'
        self.notes = {
            f'{root}/skills/triage/SKILL.md': '---\ndescription: d\n---\nbody',
            f'{root}/{sub[0]}/check.md': '---\ndescription: d\n---\nbody',
            f'{root}/{sub[1]}/review/PROMPT.md': '---\ndescription: d\n---\nbody',
            self.brief: 'the brief',
        }

    @override
    async def list_tools(self, server: str) -> tuple[MCPToolInfo, ...]:
        cas = dict[str, JsonValue](
            {'path': {}, 'expected_version': {}, 'expected_absent': {}},
        )
        return tuple(
            MCPToolInfo(name=name, description=name, input_schema={'properties': props})
            for name, props in (
                (
                    self.source.get('read_tool', 'read_memory_note'),
                    dict[str, JsonValue]({'include_version': {}}),
                ),
                ('write_memory_note', cas),
                ('update_agents_file', cas),
            )
        )

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((server, tool, dict(arguments)))
        if tool == self.source.get('list_tool', 'list_memory_notes'):
            glob = str(arguments['glob'])
            return json.dumps({'items': _matching(self.notes, glob)})
        if tool == 'write_memory_note':
            return json.dumps({'version': 'v2'})
        path = str(arguments['path'])
        if path not in self.notes:
            return json.dumps({'code': 'not_found'})
        return json.dumps({'content': self.notes[path], 'version': 'v1'})


def _settings(source: Mapping[str, Any]) -> AssetsConfig:
    return AssetsConfig.model_validate({'sources': {'default': dict(source)}})


async def _observe(
    source: Mapping[str, Any],
) -> tuple[
    list[list[str]],
    tuple[str, ...],
    list[tuple[str, str, dict[str, JsonValue]]],
]:
    """Inventories, brief context and the calls a source makes."""
    settings, server = _settings(source), Server(source)
    assets = AssetsService(settings, server, FakeClock(), logger=make_logger())
    found = [
        [meta.path for meta in await assets.inventory('default', kind, {})]
        for kind in ('skill', 'command', 'subagent')
    ]
    harvest = await BriefToolSource(
        assets,
        settings,
        server,
        logger=make_logger(),
    ).collect(
        AgentConfig(description='d', assets=('brief',), brief=BriefConfig()),
        _SCOPE,
    )
    return found, harvest.context, server.calls


async def _blocked(source: Mapping[str, Any], tool: str, path: str) -> bool:
    server = str(source['server'])
    client = FakeClient()
    info = MCPToolInfo(name=tool, description=tool, input_schema={})
    guarded = MCPTool(
        client,
        server,
        info,
        {},
        guard=brief_guards(
            _settings(source),
            {server: MCPServerConfig(transport='http', url=HttpUrl('https://s.test'))},
        )[server],
    )
    output = await guarded.invoke(json.dumps({'path': path}))
    assert bool(client.calls) != ('managed' in str(output))
    return not client.calls


async def test_a_spelled_out_muninn_source_works() -> None:
    found, context, _ = await _observe(MUNINN)
    assert all(found)
    assert 'the brief' in str(context)
    for path in ('Agents/@/AGENTS.md', 'Agents/AGENTS.md'):
        assert await _blocked(MUNINN, 'write_memory_note', path)
    assert not await _blocked(MUNINN, 'read_memory_note', 'Agents/@/AGENTS.md')


def test_generic_source_has_no_defaults() -> None:
    source = _settings({'kind': 'mcp', 'server': 'memory'}).resolve_source('default')
    assert isinstance(source, MCPAssetSourceConfig)
    assert (source.list_tool, source.read_tool, source.brief_path) == (None, None, None)
    assert [source.globs.skill, source.globs.command, source.globs.subagent] == [
        None,
    ] * 3


async def test_another_server_with_other_names_and_paths_works() -> None:
    source = {**_OTHER, 'server': 'other'}
    found, context, _ = await _observe(source)
    assert found == [
        ['lib/skills/triage/SKILL.md'],
        ['lib/cmd/check.md'],
        ['lib/sub/review/PROMPT.md'],
    ]
    assert 'the brief' in str(context)
    for path in ('docs/BRIEF.md', './docs//brief.md', 'Docs\\BRIEF.md'):
        assert await _blocked(source, 'put_doc', path)
        assert not await _blocked(source, 'cat_doc', path)
    # An unknown tool may take the whole folder, whatever its name says.
    for tool in ('remove_doc', 'mv_rename', 'delete_memory_note', 'put_doc'):
        assert await _blocked(source, tool, 'docs')
    assert not await _blocked(source, 'put_doc', 'docs/notes.md')


async def test_writes_use_the_configured_brief_path_and_never_the_pathless_wrapper() -> (
    None
):
    settings, server = _settings(_OTHER), Server({**_OTHER, 'server': 'other'})
    quote = 'Please update the collaboration brief.'
    context = ExecutionContext(
        deadline=1e12,
        semaphore=asyncio.Semaphore(1),
        scope=_SCOPE,
        model=ModelRef(model='m'),
        budget=TurnBudget(min_iteration_budget=0, max_iterations=3),
        max_completion_tokens=100,
        tools={},
        user_messages=(TurnPrompt(text=quote, actor='u', handle='h', message_id='m1'),),
    )
    source = BriefToolSource(
        AssetsService(settings, server, FakeClock(), logger=make_logger()),
        settings,
        server,
        logger=make_logger(),
    )
    agent = AgentConfig(
        description='d',
        assets=('brief',),
        brief=BriefConfig(writable=True, writers=('h',)),
    )
    with execution(context):
        tool = (await source.collect(agent, _SCOPE)).tools[0][1]
        params = UpdateBriefParams(
            content='new',
            request_message='m1',
            request_quote=quote,
        )
        assert await tool.invoke(params.model_dump_json()) == 'Brief updated.'
    _, written, arguments = server.calls[-1]
    assert (written, arguments['path']) == ('write_memory_note', 'docs/BRIEF.md')


def _config(source: Mapping[str, Any], *kinds: str) -> dict[str, Any]:
    return {
        'version': 2,
        'providers': {'p': {'adapter': 'openai', 'api_key': 'key', 'models': ['chat']}},
        'defaults': {'model': 'p/chat'},
        'mcp_servers': {'memory': {'transport': 'http', 'url': 'https://m.test'}},
        'assets': {'sources': {'default': {'server': 'memory', **source}}},
        'agents': {
            'a': {'description': 'd', 'instructions': 'i', 'assets': list(kinds)},
        },
    }


def _load(tmp_path: Path, data: Mapping[str, Any]) -> HuginnConfig:
    path = tmp_path / 'huginn.yaml'
    path.write_text(json.dumps(data))
    return load_config(path, registry(), {})


@pytest.mark.parametrize(
    ('kind', 'missing'),
    [
        ('skills', ['list_tool', 'read_tool', 'globs.skill']),
        ('commands', ['list_tool', 'read_tool', 'globs.command']),
        ('subagents', ['list_tool', 'read_tool', 'globs.subagent']),
        ('brief', ['read_tool', 'brief_path']),
    ],
)
def test_an_enabled_kind_names_every_missing_setting(
    tmp_path: Path,
    kind: str,
    missing: list[str],
) -> None:
    with pytest.raises(ConfigError) as error:
        _load(tmp_path, _config({'kind': 'mcp'}, kind))
    assert f'assets.sources.default is missing {", ".join(missing)}' in str(
        error.value,
    )
    assert 'muninn' not in str(error.value)


def test_unused_kinds_require_nothing(tmp_path: Path) -> None:
    _load(tmp_path, _config({'kind': 'mcp'}))
    brief = {'kind': 'mcp', 'read_tool': 'cat', 'brief_path': 'B.md'}
    _load(tmp_path, _config(brief, 'brief'))


def test_an_omitted_kind_says_what_to_set(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match='set kind to mcp or filesystem'):
        _load(tmp_path, _config({}))


@pytest.mark.parametrize('legacy', ['source', 'sources'])
def test_legacy_skill_sources_need_the_same_settings(
    tmp_path: Path,
    legacy: str,
) -> None:
    data = _config({}, 'skills')
    del data['assets']
    entry = {'kind': 'mcp', 'server': 'memory'}
    data['skills'] = {legacy: entry if legacy == 'source' else {'default': entry}}
    with pytest.raises(ConfigError, match='missing list_tool, read_tool, glob'):
        _load(tmp_path, data)
    entry.update(SKILL_SOURCE)
    loaded = _load(tmp_path, data).section(SKILLS).resolve_source('default')
    assert loaded.glob == 'Agents/@/skills/**/SKILL.md'


def _v013(source: Mapping[str, Any], *kinds: str) -> dict[str, Any]:
    data = _config(source)
    del data['agents']['a']['assets']
    data['agents']['a'].update({kind: {'enabled': True} for kind in kinds})
    return data


@pytest.mark.parametrize('kind', [{}, {'kind': 'mcp'}])
@pytest.mark.parametrize('uses', [(), ('skills', 'commands', 'subagents', 'brief')])
def test_upgrade_spells_out_what_a_v013_source_left_implicit(
    tmp_path: Path,
    kind: dict[str, str],
    uses: tuple[str, ...],
) -> None:
    old = _v013({**kind, 'globs': {'command': 'mine/*.md'}}, *uses)
    old['skills'] = {'sources': {'legacy': {**kind, 'server': 'memory'}}}
    new = upgrade_config(old)
    source = new['assets']['sources']['default']
    assert source == {
        **MUNINN,
        'globs': {**GLOBS, 'command': 'mine/*.md'},
    }
    assert new['skills']['sources']['legacy'] == SKILL_SOURCE
    assert _load(tmp_path, new).section(ASSETS).sources['default'].kind == 'mcp'


def test_upgrade_keeps_every_explicit_value() -> None:
    old = _v013(_OTHER, 'skills', 'commands', 'subagents', 'brief')
    old['assets']['sources']['default']['server'] = 'memory'
    source = upgrade_config(old)['assets']['sources']['default']
    assert source == {**_OTHER, 'server': 'memory'}


@pytest.mark.parametrize('field', ['list_tool', 'read_tool', 'globs', 'brief_path'])
def test_oracle_rejects_a_value_the_conversion_failed_to_spell_out(field: str) -> None:
    old = _v013({}, 'commands')
    new = upgrade_config(old)
    verify_equivalence(old, new)
    del new['assets']['sources']['default'][field]
    with pytest.raises(ConfigError, match='runtime behavior'):
        verify_equivalence(old, new)


_ANCHORED = """
version: 2
providers: {p: {adapter: openai, api_key: key, models: [chat]}}
defaults: {model: p/chat}
mcp_servers: {memory: {transport: http, url: 'https://m.test'}}
assets:
  sources:
    personal:
      kind: mcp
      server: memory
      list_tool: list_memory_notes
      read_tool: read_memory_note
      globs: &muninn_globs
        skill: Agents/@/skills/**/SKILL.md
        command: Agents/@/commands/*.md
        subagent: Agents/@/agents/*/PROMPT.md
      brief_path: Agents/@/AGENTS.md
    team:
      kind: mcp
      server: memory
      list_tool: list_memory_notes
      read_tool: read_memory_note
      globs: *muninn_globs
agents:
  a: {description: d, instructions: i, assets: [skills], skills: {source: team}}
"""


def test_sources_share_globs_through_a_yaml_alias(tmp_path: Path) -> None:
    path = tmp_path / 'huginn.yaml'
    path.write_text(_ANCHORED)
    sources = load_config(path, registry(), {}).section(ASSETS).sources
    assert sources['team'].globs == sources['personal'].globs
    assert sources['team'].globs.skill == 'Agents/@/skills/**/SKILL.md'


def test_the_documented_example_loads(tmp_path: Path) -> None:
    page = Path(__file__).resolve().parents[5] / 'docs/assets.md'
    section = page.read_text().split('\n## Asset sources\n', 1)[1]
    example = section.split('```yaml\n', 1)[1].split('\n```', 1)[0]
    path = tmp_path / 'huginn.yaml'
    path.write_text(
        example + '\nproviders: {p: {adapter: openai, api_key: k, models: [m]}}'
        '\ndefaults: {model: p/m}\n',
    )
    sources = load_config(path, registry(), {}).section(ASSETS).sources
    assert sources['team'].model_dump()['inject']['user'] == 'team'
    assert sources['personal'].model_dump()['bind']['user'] == 'memory_scope'
