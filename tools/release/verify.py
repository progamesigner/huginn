"""Refuse a release tag that is malformed or disagrees with pyproject.toml."""

import re
import sys
import tomllib
from pathlib import Path

# NOTE: only pre-releases PEP 440 can spell, so the tag and pyproject.toml can always agree
TAG = re.compile(r'v(\d+\.\d+\.\d+)(?:-(alpha|beta|rc)\.(\d+))?')
PEP440 = re.compile(
    r'(\d+\.\d+\.\d+)(?:[-_.]?(a|alpha|b|beta|c|rc|pre|preview)[-_.]?(\d+))?',
)
LABELS = {'alpha': 'a', 'beta': 'b', 'c': 'rc', 'pre': 'rc', 'preview': 'rc'}


def tag_version(tag: str) -> str:
    """The tag's version as PEP 440 normalizes it."""
    match = TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f'tag {tag} is not vX.Y.Z or vX.Y.Z-alpha.N, -beta.N or -rc.N')
    return _normalized(*match.groups())


def project_version(version: str) -> str:
    """pyproject.toml's version as PEP 440 normalizes it."""
    match = PEP440.fullmatch(version.lower())
    if match is None:
        raise ValueError(
            f'pyproject.toml version {version} is not X.Y.Z or a pre-release of it',
        )
    return _normalized(*match.groups())


def _normalized(release: str, label: str | None, number: str | None) -> str:
    if label is None or number is None:
        return release
    return f'{release}{LABELS.get(label, label)}{int(number)}'


def main(tag: str) -> None:
    version = tomllib.loads(Path('pyproject.toml').read_text())['project']['version']
    try:
        if tag_version(tag) != project_version(version):
            raise ValueError(
                f'tag {tag} does not match pyproject.toml version {version}',
            )
    except ValueError as error:
        sys.exit(str(error))


if __name__ == '__main__':
    main(sys.argv[1])
