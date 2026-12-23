"""One hostile file must not take the rest of a library with it."""

import time
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from app.features.agents.config import AgentConfig
from app.features.agents.contracts import SubagentServiceContract
from app.features.agents.entities import TurnScope
from app.features.assets.config import AssetsConfig
from app.features.assets.services import AssetsService
from app.features.subagents.tools import SubagentToolSource
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger

_GOOD = '---\ndescription: fine\n---\nbody'


def _bomb(levels: int) -> str:
    lines = ['a0: &a0 [x, x]']
    lines += [f'a{i}: &a{i} [*a{i - 1}, *a{i - 1}]' for i in range(1, levels)]
    return '\n'.join(lines)


@pytest.mark.parametrize(
    'front',
    [
        'a: ' + '[' * 3000,
        'a: ' + '[' * 3000 + ']' * 3000,
        'a: &a [*a]',
        _bomb(30),
        'a: !!bool nope',
        'a: !!int ""',
        'a: !!timestamp nope',
        'a: ' + 'x' * 20000,
        None,
    ],
    ids=['deep', 'closed', 'cycle', 'bomb', 'bool', 'int', 'time', 'large', 'binary'],
)
async def test_hostile_files_are_skipped_alone(
    tmp_path: Path,
    front: str | None,
) -> None:
    for name in ('good', 'evil'):
        (tmp_path / name).mkdir()
    (tmp_path / 'good' / 'PROMPT.md').write_text(_GOOD)
    bad = tmp_path / 'evil' / 'PROMPT.md'
    if front is None:
        bad.write_bytes(b'\xff\xfe\x00')
    else:
        bad.write_text(f'---\n{front}\n---\nbody')
    config = AssetsConfig.model_validate(
        {
            'sources': {
                'default': {
                    'kind': 'filesystem',
                    'root': tmp_path,
                    'globs': {'subagent': '*/PROMPT.md'},
                },
            },
        },
    )
    assets = AssetsService(config, None, FakeClock(), logger=make_logger())
    started = time.monotonic()

    found = await assets.inventory('default', 'subagent', {})

    assert [meta.name for meta in found] == ['good']
    assert time.monotonic() - started < 5
    await SubagentToolSource(
        assets,
        config,
        create_autospec(SubagentServiceContract, instance=True),
        logger=make_logger(),
    ).collect(
        AgentConfig(description='d', assets=('subagents',)),
        TurnScope(actor='user:1', agent='a', channel='c', chat='1'),
    )
