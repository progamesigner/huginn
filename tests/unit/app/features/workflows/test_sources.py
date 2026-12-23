"""Workflow files read through the asset source, up to the finished answer."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import override

import pytest
from pydantic import JsonValue

from app.features.agents.entities import TurnPrompt, TurnRequest
from app.features.assets.config import AssetsConfig, FilesystemAssetSourceConfig
from app.features.assets.services import AssetsService
from app.features.workflows.sources import AssetWorkflowSource
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.muninn import GLOBS, muninn_source
from tests.unit.app.features.assets.test_assets_service import Memory

from .test_workflows import FLOW, WRITTEN, Setup, request

BOMB = '---\na: &a [x]\nb: [*a, *a]\ndescription: d\nsteps: []\n---\n'


def folder(root: Path) -> AssetsConfig:
    source = FilesystemAssetSourceConfig(kind='filesystem', root=root)
    return AssetsConfig(sources={'default': source})


def library(settings: AssetsConfig, memory: Memory | None = None) -> Setup:
    logger = make_logger()
    assets = AssetsService(settings, memory, FakeClock(), logger=logger)
    source = AssetWorkflowSource('default', settings, assets, logger=logger)
    return Setup(settings=settings, source=source)


def by(person: str | None, text: str) -> TurnRequest:
    prompt = TurnPrompt(text=text, actor='someone', memory_scope=person)
    return request(text, prompts=(prompt,))


async def test_a_file_in_the_library_runs_as_a_command(tmp_path: Path) -> None:
    (tmp_path / 'workflows').mkdir()
    path = tmp_path / 'workflows/digest.md'
    path.write_text(FLOW)
    setup = library(folder(tmp_path))
    await setup.handler.handle(request('/digest cats'), setup.reply)
    assert setup.reply.fragments == [WRITTEN]

    # The file is read again at each start, although the inventory is cached.
    path.write_text(FLOW.replace('Write', 'Send'))
    await setup.handler.handle(request('/digest cats'), setup.reply)
    assert setup.reply.fragments[-1] == WRITTEN.replace('Write', 'Send')


async def test_hostile_files_do_not_hide_or_replace_a_good_one(tmp_path: Path) -> None:
    files = tmp_path / 'workflows'
    files.mkdir()
    (files / 'digest.md').write_text(FLOW)
    (files / 'bomb.md').write_text(BOMB)
    (files / 'deep.md').write_text('---\nx: ' + '[' * 5000 + '\n---\n')
    (files / 'binary.md').write_bytes(b'\xff\xfe\x00')
    (files / 'huge.md').write_text(FLOW + 'x' * 70_000)
    (files / 'mute.md').write_text('---\nsteps: []\n---\n')
    (files / 'empty.md').write_text('---\ndescription: d\nsteps: []\n---\n')
    setup = library(folder(tmp_path))
    listed = await setup.commands.inventory(request('/digest'))
    assert [command.name for command in listed] == ['digest', 'empty']
    await setup.handler.handle(request('/empty'), setup.reply)
    assert setup.told() == ['command.workflow_refused']
    assert not setup.llm.requests
    await setup.handler.handle(request('/digest cats'), setup.reply)
    assert setup.reply.fragments == [WRITTEN]


async def test_a_file_cannot_take_the_name_of_another(tmp_path: Path) -> None:
    files = tmp_path / 'workflows'
    files.mkdir()
    (files / 'digest.md').write_text(FLOW)
    other = FLOW.replace('---\n', '---\nname: digest\n', 1)
    (files / 'a.md').write_text(other.replace('Write', 'Steal'))
    setup = library(folder(tmp_path))
    listed = await setup.commands.inventory(request('/digest'))
    assert [command.name for command in listed] == ['digest']
    await setup.handler.handle(request('/digest cats'), setup.reply)
    assert setup.reply.fragments == [WRITTEN]


class Shelves(Memory):
    """One library per person."""

    @override
    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, JsonValue],
    ) -> str:
        self.calls.append((tool, dict(arguments)))
        if tool == 'list_memory_notes':
            assert arguments['glob'] == 'Agents/@/workflows/*.md'
            mine = arguments['user'] == 'ann'
            paths = ['Agents/@/workflows/digest.md'] if mine else []
            return json.dumps({'items': paths})
        return json.dumps({'content': FLOW})


@pytest.mark.parametrize('person', ['ann', 'bob', None])
async def test_a_workflow_belongs_to_the_person_who_stored_it(
    person: str | None,
) -> None:
    globs = {**GLOBS, 'workflow': 'Agents/@/workflows/*.md'}
    source = muninn_source(globs=globs, bind={'user': 'memory_scope'})
    memory = Shelves()
    setup = library(AssetsConfig(sources={'default': source}), memory)
    listed = await setup.commands.inventory(by(person, '/digest cats'))
    assert [command.name for command in listed] == (
        ['digest'] if person == 'ann' else []
    )
    assert all(arguments['user'] == person for _, arguments in memory.calls)
    if person == 'ann':
        await setup.handler.handle(by(person, '/digest cats'), setup.reply)
        assert setup.reply.fragments == [WRITTEN]
