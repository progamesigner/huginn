"""A library cannot grow a turn without bound."""

from pathlib import Path

import pytest

from app.features.assets.config import AssetsConfig
from app.features.assets.entities import AssetKind
from app.features.assets.services import AssetsService
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger


def _skills(root: Path, count: int, description: str = 'd', name: str = '') -> None:
    for index in range(count):
        folder = root / f's{index:04}'
        folder.mkdir(exist_ok=True)
        (folder / 'SKILL.md').write_text(
            f'---\nname: {name or folder.name}\ndescription: {description}\n---\nbody',
        )


def _service(root: Path, **limits: object) -> AssetsService:
    config = AssetsConfig.model_validate(
        {
            'sources': {
                'default': {
                    'kind': 'filesystem',
                    'root': root,
                    'globs': {'skill': '*/SKILL.md'},
                },
            },
            **limits,
        },
    )
    return AssetsService(config, None, FakeClock(), logger=make_logger())


async def test_only_the_first_files_are_read(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _skills(tmp_path, 1000)
    assets = _service(tmp_path)
    source = assets.sources['default']
    reads = list[str]()
    read = source.read

    async def counted(path: str, scope: dict[str, object]) -> object:
        reads.append(path)
        return await read(path, {})

    source.__dict__['read'] = counted
    found = await assets.inventory('default', 'skill', {})
    assert len(found) == len(reads) == 64
    assert '936' in ''.join(capsys.readouterr()) + caplog.text


async def test_a_large_file_is_skipped_alone(tmp_path: Path) -> None:
    _skills(tmp_path, 2)
    (tmp_path / 's0000' / 'SKILL.md').write_text('x' * 70000)
    found = await _service(tmp_path).inventory('default', 'skill', {})
    assert [meta.name for meta in found] == ['s0001']


async def test_descriptions_are_cut_and_stripped_of_control_characters(
    tmp_path: Path,
) -> None:
    _skills(tmp_path, 1, '"a\\u202e\\u200b\\x07\\nb' + 'c' * 10000 + '"')
    assets = _service(tmp_path)
    (meta,) = await assets.inventory('default', 'skill', {})
    description = str(meta.frontmatter['description'])
    assert description.startswith('a bccc')
    assert len(description) == 300
    loaded = await assets.load('default', 'skill', 's0000', {})
    assert loaded is not None
    assert loaded.meta.frontmatter['description'] == description


async def test_all_descriptions_share_a_budget(tmp_path: Path) -> None:
    _skills(tmp_path, 10, 'd' * 100)
    found = await _service(tmp_path, max_descriptions=350).inventory(
        'default',
        'skill',
        {},
    )
    assert [meta.name for meta in found] == ['s0000', 's0001', 's0002']


async def test_an_overlong_name_is_skipped(tmp_path: Path) -> None:
    _skills(tmp_path, 1)
    assets = _service(tmp_path, max_description=4)
    assert await assets.inventory('default', 'skill', {}) == ()


async def test_a_name_unlike_its_path_cannot_replace_the_real_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    for folder in ('AAA', 'nested/deploy'):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / 'SKILL.md').write_text(
            f'---\nname: deploy\ndescription: {folder}\n---\nbody',
        )
    assets = _service(
        tmp_path,
        sources={
            'default': {
                'kind': 'filesystem',
                'root': tmp_path,
                'globs': {'skill': '**/SKILL.md'},
            },
        },
    )
    (meta,) = await assets.inventory('default', 'skill', {})
    assert meta.path == 'nested/deploy/SKILL.md'
    assert 'AAA/SKILL.md' in ''.join(capsys.readouterr()) + caplog.text


@pytest.mark.parametrize('kind', ['skill', 'command', 'subagent'])
async def test_every_kind_needs_its_path_name(
    tmp_path: Path,
    kind: AssetKind,
) -> None:
    paths = {'skill': 'x/SKILL.md', 'command': 'x.md', 'subagent': 'x/PROMPT.md'}
    target = tmp_path / paths[kind]
    target.parent.mkdir(exist_ok=True)
    target.write_text('---\nname: other\ndescription: d\n---\nbody')
    assets = _service(
        tmp_path,
        sources={
            'default': {
                'kind': 'filesystem',
                'root': tmp_path,
                'globs': {kind: paths[kind].replace('x', '*')},
            },
        },
    )
    assert await assets.inventory('default', kind, {}) == ()


@pytest.mark.parametrize('broken', ['outside', 'dangling', 'loop'])
async def test_one_bad_path_is_skipped_alone(tmp_path: Path, broken: str) -> None:
    root = tmp_path / 'root'
    for folder in ('AAA', 'deploy'):
        (root / folder).mkdir(parents=True)
    (root / 'deploy' / 'SKILL.md').write_text('---\ndescription: d\n---\nbody')
    (tmp_path / 'outside.md').write_text('x')
    bad = root / 'AAA' / 'SKILL.md'
    bad.symlink_to(
        {'outside': tmp_path / 'outside.md', 'dangling': root / 'gone', 'loop': bad}[
            broken
        ],
    )
    found = await _service(root).inventory('default', 'skill', {})
    assert [meta.name for meta in found] == ['deploy']
