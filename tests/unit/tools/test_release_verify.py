import runpy
from pathlib import Path

import pytest
import yaml

_WORKFLOW = Path(__file__).resolve().parents[3] / '.github/workflows/release.yaml'
_STEPS = yaml.safe_load(_WORKFLOW.read_text())['jobs']['promote']['steps']
_VERIFY = next(step['run'] for step in _STEPS if step.get('id') == 'version')


def verify(
    tag: str,
    version: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / 'pyproject.toml').write_text(f'[project]\nversion = "{version}"\n')
    script = tmp_path / 'verify.py'
    script.write_text(_VERIFY)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('GITHUB_REF_NAME', tag)
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'output'))
    runpy.run_path(str(script))


@pytest.mark.parametrize(
    ('tag', 'version'),
    [
        ('v1.2.3', '1.2.3'),
        ('v0.12.0-rc.1', '0.12.0rc1'),
        ('v0.12.0-rc.1', '0.12.0-rc.1'),
        ('v0.12.0-rc.1', '0.12.0.RC1'),
        ('v1.0.0-alpha.2', '1.0.0a2'),
        ('v1.0.0-beta.10', '1.0.0-beta.10'),
        ('v1.0.0-rc.1', '1.0.0c1'),
    ],
)
def test_a_tag_matches_every_spelling_of_its_version(
    tag: str,
    version: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify(tag, version, tmp_path, monkeypatch)
    assert (
        tmp_path / 'output'
    ).read_text() == f'prerelease={str("-" in tag).lower()}\n'


@pytest.mark.parametrize(
    ('tag', 'version'),
    [
        ('v1.2.3', '1.2.4'),
        ('v0.12.0-rc.1', '0.12.0'),
        ('v0.12.0-rc.1', '0.12.0rc2'),
        ('v0.12.0', '0.12.0rc1'),
        ('v1.0.0-beta.1', '1.0.0a1'),
    ],
)
def test_a_tag_differs_from_any_other_version(
    tag: str,
    version: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match='does not match Python version'):
        verify(tag, version, tmp_path, monkeypatch)


@pytest.mark.parametrize(
    'tag',
    ['1.2.3', 'v1.2', 'v1.2.3-rc1', 'v1.2.3-rc.1.2', 'v1.2.3-dev.1', 'v1.2.3+build.1'],
)
def test_a_tag_outside_the_release_spelling_is_refused(
    tag: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match='does not match Python version'):
        verify(tag, '1.2.3', tmp_path, monkeypatch)
