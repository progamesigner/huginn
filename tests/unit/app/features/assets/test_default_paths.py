"""Locations: Muninn's private channel, and a plain local folder by default."""

import json
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import ClassVar, override

import pytest
from pydantic import JsonValue

from app.features.agents.config import AgentConfig, BriefConfig
from app.features.agents.entities import TurnScope
from app.features.assets.config import (
    AssetsConfig,
    AssetSourceConfig,
    FilesystemAssetSourceConfig,
)
from app.features.assets.entities import AssetKind
from app.features.assets.services import AssetsService
from app.features.briefs.tools import BriefToolSource
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.muninn import muninn_source
from tests.unit.app.features.mcp.test_bridge import FakeClient

_KINDS = ('skill', 'command', 'subagent')
_FILES = {
    'skills/triage/SKILL.md': '---\nname: triage\ndescription: d\n---\nbody',
    'commands/check.md': '---\ndescription: d\n---\nbody',
    'agents/review/PROMPT.md': '---\ndescription: d\n---\nbody',
    'AGENTS.md': 'the brief',
}


def _matching(paths: Iterable[str], glob: str) -> list[str]:
    return [path for path in paths if PurePosixPath(path).full_match(glob)]


class Vault(FakeClient):
    """Lists and reads like Muninn: private notes live under Agents/@/."""

    notes: ClassVar = {f'Agents/@/{path}': text for path, text in _FILES.items()}

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        if tool == 'list_memory_notes':
            return json.dumps({'items': _matching(self.notes, str(arguments['glob']))})
        path = str(arguments['path'])
        if path not in self.notes:
            return json.dumps({'code': 'not_found'})
        return json.dumps({'content': self.notes[path]})


def _write(root: Path, files: Mapping[str, str]) -> None:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _assets(source: AssetSourceConfig) -> tuple[AssetsService, AssetsConfig]:
    config = AssetsConfig(sources={'default': source})
    return AssetsService(config, Vault(), FakeClock(), logger=make_logger()), config


async def _names(assets: AssetsService) -> list[list[str]]:
    return [
        [meta.name for meta in await assets.inventory('default', kind, {})]
        for kind in _KINDS
    ]


async def _brief(assets: AssetsService, config: AssetsConfig) -> str:
    source = BriefToolSource(assets, config, Vault(), logger=make_logger())
    agent = AgentConfig(description='d', assets=('brief',), brief=BriefConfig())
    scope = TurnScope(agent='a', actor='u', channel='c', chat='1', handle='h')
    harvest = await source.collect(agent, scope)
    return ''.join(harvest.context)


async def test_muninn_source_finds_the_private_channel() -> None:
    assets, config = _assets(muninn_source(server='memory'))
    assert await _names(assets) == [['triage'], ['check'], ['review']]
    assert 'the brief' in await _brief(assets, config)


async def test_filesystem_defaults_find_a_plain_folder(tmp_path: Path) -> None:
    _write(tmp_path, _FILES)
    assets, config = _assets(
        FilesystemAssetSourceConfig(kind='filesystem', root=tmp_path),
    )
    assert await _names(assets) == [['triage'], ['check'], ['review']]
    assert 'the brief' in await _brief(assets, config)


@pytest.mark.parametrize('kind', _KINDS)
async def test_one_explicit_filesystem_glob_wins_and_the_rest_default(
    tmp_path: Path,
    kind: AssetKind,
) -> None:
    custom = {
        'skill': ('mine/*/SKILL.md', 'mine/other/SKILL.md', 'other'),
        'command': ('mine/*.md', 'mine/other.md', 'other'),
        'subagent': ('mine/*/PROMPT.md', 'mine/other/PROMPT.md', 'other'),
    }
    glob, path, name = custom[kind]
    _write(tmp_path, {**_FILES, path: '---\ndescription: d\n---\nbody'})
    assets, _ = _assets(
        FilesystemAssetSourceConfig.model_validate(
            {'kind': 'filesystem', 'root': tmp_path, 'globs': {kind: glob}},
        ),
    )
    expected = dict(zip(_KINDS, ('triage', 'check', 'review'), strict=True))
    expected[kind] = name
    assert await _names(assets) == [[expected[item]] for item in _KINDS]
