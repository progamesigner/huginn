import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / 'tools' / 'release' / 'verify.py'
_SPEC = importlib.util.spec_from_file_location('verify', _PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
verify = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify)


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
def test_a_tag_matches_every_spelling_of_its_version(tag: str, version: str) -> None:
    assert verify.tag_version(tag) == verify.project_version(version)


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
def test_a_tag_differs_from_any_other_version(tag: str, version: str) -> None:
    assert verify.tag_version(tag) != verify.project_version(version)


@pytest.mark.parametrize(
    'tag',
    ['1.2.3', 'v1.2', 'v1.2.3-rc1', 'v1.2.3-rc.1.2', 'v1.2.3-dev.1', 'v1.2.3+build.1'],
)
def test_a_tag_outside_the_release_spelling_is_refused(tag: str) -> None:
    with pytest.raises(ValueError, match=r'is not vX\.Y\.Z'):
        verify.tag_version(tag)
