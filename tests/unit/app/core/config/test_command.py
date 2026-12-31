import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import override

import pytest
from typer.testing import CliRunner, Result

from app.core.application import App
from app.core.config.loader import load_config
from app.core.config.registry import SectionRegistry
from app.core.providers.bootstrap import BootstrapProvider
from app.core.settings import HuginnSettings
from app.providers import HuginnCommandProvider, HuginnProvider
from lib.command import CommandContract
from tests.helpers.config import registry
from tests.helpers.settings import app_with, make_settings

runner = CliRunner()

_VALID = """version: 2
providers:
  openai:
    adapter: openai
    api_key: test
    models: [gpt-5-mini]

defaults:
  model: openai/gpt-5-mini
tools:
  websearch:
    kind: websearch
    api_key: felo-key
agents:
  scout:
    description: Research agent
    instructions: You are scout, a secret persona.
    tools:
    - name: websearch
mcp_servers:
  memory:
    transport: http
    url: https://memory.test
channels:
  support_bot:
    kind: telegram
    token: telegram-token
    secret_token: telegram-secret
    agent: scout
"""


def invoke_cli(
    arguments: list[str],
    settings: HuginnSettings | None = None,
) -> Result:
    container = (App() if settings is None else app_with(settings)).build(
        BootstrapProvider(),
        HuginnProvider(),
        HuginnCommandProvider(),
    )
    return runner.invoke(container.resolve(CommandContract).app, arguments)


def write_config(path: Path, text: str = _VALID) -> Path:
    path.write_text(text)
    return path


def test_validate_prints_summary(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')

    result = invoke_cli(['config', 'validate', str(path)])

    assert result.exit_code == 0
    assert 'scout' in result.output
    assert 'websearch' in result.output
    assert 'memory' in result.output


def test_validate_never_echoes_instructions(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')

    result = invoke_cli(['config', 'validate', str(path)])

    assert 'secret persona' not in result.output


def test_validate_defaults_to_settings_config_file(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')

    result = invoke_cli(
        ['config', 'validate'],
        make_settings(config_file=path),
    )

    assert result.exit_code == 0


def test_validate_reports_field_path_on_bad_reference(tmp_path: Path) -> None:
    bad = _VALID.replace('name: websearch', 'name: nonexistent')
    path = write_config(tmp_path / 'huginn.yaml', bad)

    result = invoke_cli(['config', 'validate', str(path)])

    assert result.exit_code == 1
    assert 'agents.scout.tools[0].name' in result.stderr


def test_validate_fails_on_missing_file(tmp_path: Path) -> None:
    result = invoke_cli(['config', 'validate', str(tmp_path / 'missing.yaml')])

    assert result.exit_code == 1


def test_cli_builds_without_ext_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('EXT_FELO_API_KEY', raising=False)
    path = write_config(tmp_path / 'huginn.yaml')

    result = invoke_cli(['config', 'validate', str(path)])

    assert result.exit_code == 0


def test_schema_prints_json_schema() -> None:
    result = invoke_cli(['config', 'schema'])

    assert result.exit_code == 0
    assert 'agents' in json.loads(result.output)['properties']


class _AnyEnvironment(Mapping[str, str]):
    """Every variable set, to a value that passes for a token and a URL alike."""

    @override
    def __getitem__(self, name: str) -> str:
        return 'https://placeholder.test'

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(())

    @override
    def __len__(self) -> int:
        return 0


def test_the_example_config_is_valid() -> None:
    container = App().build(
        BootstrapProvider(),
        HuginnProvider(),
        HuginnCommandProvider(),
    )
    example = Path(__file__).resolve().parents[5] / 'huginn.example.yaml'

    config = load_config(example, container.resolve(SectionRegistry), _AnyEnvironment())

    assert 'agents' in config.sections


def test_the_default_comments_in_the_example_match_the_schema(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[5] / 'huginn.example.yaml'
    restored = tmp_path / 'restored.yaml'
    restored.write_text(
        re.sub(r'^(\s*)# Default: ', r'\1', example.read_text(), flags=re.MULTILINE),
    )
    sections = registry()
    assert (
        load_config(restored, sections, _AnyEnvironment()).sections
        == load_config(example, sections, _AnyEnvironment()).sections
    )
