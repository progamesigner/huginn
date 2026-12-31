from pathlib import Path

import pytest

from app.core.application import App
from app.core.config.exceptions import MissingConfigFileError
from app.core.config.registry import HuginnConfig
from app.core.settings import HuginnSettings
from app.features.agents.config import AGENTS
from app.providers.contributions import AgentContributions, CoreContributions
from tests.helpers.settings import app_with, make_settings

_MINIMAL = """version: 2
providers:
  openai:
    adapter: openai
    api_key: test
    models: [gpt-5-mini]

defaults:
  model: openai/gpt-5-mini
agents:
  scout:
    description: Research agent
    instructions: You are scout.
"""


def write_config(path: Path) -> Path:
    path.write_text(_MINIMAL)
    return path


def build_app(
    path: Path | None = None,
    settings: HuginnSettings | None = None,
) -> App:
    settings = settings or HuginnSettings()
    if path is not None:
        settings = settings.model_copy(update={'config_file': path})
    return app_with(settings).build(AgentContributions(), CoreContributions())


def test_provider_loads_config_from_explicit_path(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')
    app = build_app(path)

    config = app.resolve(HuginnConfig)

    assert 'scout' in config.section(AGENTS).root


def test_provider_defaults_to_settings_config_file(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')
    app = build_app(settings=make_settings(config_file=path))

    config = app.resolve(HuginnConfig)

    assert 'scout' in config.section(AGENTS).root


def test_config_is_shared(tmp_path: Path) -> None:
    path = write_config(tmp_path / 'huginn.yaml')
    app = build_app(path)

    assert app.resolve(HuginnConfig) is app.resolve(HuginnConfig)


def test_config_loads_lazily(tmp_path: Path) -> None:
    app = build_app(tmp_path / 'missing.yaml')

    with pytest.raises(MissingConfigFileError):
        app.resolve(HuginnConfig)
