from pathlib import Path

import pytest

from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.agents.config import DEFAULTS, resolve_selection
from app.providers import HuginnProvider
from tests.helpers.settings import app_with, make_settings

_CONFIG = """
version: 2
providers:
  bifrost:
    adapter: openai
    api_key: test
    models: [openai/gpt-5.6-sol]
  jev:
    type: decision
    adapter: typesafe
    api_key: test
    models: [typesafe/jev]
runners:
  workstation:
    token: runner-key
defaults:
  model: bifrost/openai/gpt-5.6-sol
agents:
  scout:
    description: Scout
    instructions: Scout
"""


def _load(tmp_path: Path, text: str) -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(text)
    return (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )


def test_model_reference_splits_only_the_first_slash(tmp_path: Path) -> None:
    config = _load(tmp_path, _CONFIG)
    ref = resolve_selection(None, config.section(DEFAULTS))
    assert ref.provider == 'bifrost'
    assert ref.model == 'openai/gpt-5.6-sol'


@pytest.mark.parametrize(
    ('model', 'message'),
    [
        ('gpt-5', 'unknown provider or runner'),
        ('/gpt-5', 'unknown provider or runner'),
        ('bifrost/', 'must be provider/model'),
        ('ghost/gpt-5', 'unknown provider'),
        ('jev/typesafe/jev', 'unknown provider'),
        ('bifrost/missing', 'does not list'),
    ],
)
def test_invalid_model_has_field_path(
    tmp_path: Path,
    model: str,
    message: str,
) -> None:
    text = _CONFIG + f'    use: [{model}]\n'
    with pytest.raises(ConfigError, match=rf'agents.scout.use\[0\]: .*{message}'):
        _load(tmp_path, text)


def test_removed_provider_key_explains_replacement(tmp_path: Path) -> None:
    text = _CONFIG + '    provider: bifrost\n    use: [bifrost/openai/gpt-5.6-sol]\n'
    with pytest.raises(
        ConfigError,
        match=r'agents.scout.provider: removed; write model: bifrost/MODEL',
    ):
        _load(tmp_path, text)


def test_decision_router_rejects_llm_provider(tmp_path: Path) -> None:
    text = (
        _CONFIG
        + """
api_keys:
  test:
    token: test
    agents: [scout]
    router:
      engine: decision
      fallback: scout
      model: bifrost/openai/gpt-5.6-sol
"""
    )
    with pytest.raises(
        ConfigError,
        match=r'api_keys\.test\.router\.model: unknown decision',
    ):
        _load(tmp_path, text)


@pytest.mark.parametrize(
    ('body', 'path'),
    [
        ('defaults:\n  provider: bifrost\n  model: openai/gpt-5.6-sol\n', 'defaults'),
        (
            '    subagents:\n      definitions:\n        child:\n          description: Child\n          instructions: Child\n          provider: bifrost\n          model: openai/gpt-5.6-sol\n',
            'agents.scout.subagents.definitions.child',
        ),
    ],
)
def test_removed_provider_keys_have_config_paths(
    tmp_path: Path,
    body: str,
    path: str,
) -> None:
    text = _CONFIG + '    use: [bifrost/openai/gpt-5.6-sol]\n' + body
    with pytest.raises(
        ConfigError,
        match=rf'{path}.provider: removed; write model: bifrost/openai/gpt-5.6-sol',
    ):
        _load(tmp_path, text)


@pytest.mark.parametrize('field', ['chain', 'subagent', 'defaults'])
def test_all_explicit_chat_models_are_validated(tmp_path: Path, field: str) -> None:
    bodies = {
        'chain': '    use: [bifrost/openai/gpt-5.6-sol, ghost/chat]\n',
        'subagent': '    subagents:\n      definitions:\n        child: {description: Child, instructions: Child, model: ghost/chat}\n',
        'defaults': 'defaults:\n  model: ghost/chat\n',
    }
    paths = {
        'chain': r'agents.scout.use\[1\]',
        'subagent': 'agents.scout.subagents.definitions.child.model',
        'defaults': 'defaults.model',
    }
    text = _CONFIG + bodies[field]
    if field == 'defaults':
        text = text.replace(
            '    instructions: Scout\n',
            '    instructions: Scout\n    use: [bifrost/openai/gpt-5.6-sol]\n',
        )
    with pytest.raises(ConfigError, match=rf'{paths[field]}: unknown provider'):
        _load(tmp_path, text)


@pytest.mark.parametrize('section', ['api_keys', 'channels'])
def test_empty_router_model_is_rejected_at_its_config_path(
    tmp_path: Path,
    section: str,
) -> None:
    credentials = (
        '    token: test\n    agents: [scout]\n'
        if section == 'api_keys'
        else '    kind: telegram\n    token: test\n    secret_token: test\n    agents: [scout]\n'
    )
    text = (
        _CONFIG
        + f'{section}:\n  test:\n'
        + credentials
        + """    router:
      fallback: scout
      model: ""
"""
    )
    with pytest.raises(
        ConfigError,
        match=rf"{section}.test.router.model: '' must be provider/model",
    ):
        _load(tmp_path, text)
