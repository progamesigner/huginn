from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config.exceptions import ConfigError
from app.core.config.llm import ProviderConfig
from app.core.config.providers import PROVIDERS
from app.core.config.registry import HuginnConfig
from app.core.providers.llm import _build_providers
from app.providers import HuginnProvider
from tests.helpers.settings import app_with, make_settings

_CONFIG = """
version: 2
providers:
  gateway:
    adapter: openai
    api_key: test
{models}
runners:
  workstation:
    token: runner-key
defaults:
  model: gateway/{model}
agents:
  scout:
    description: Scout
    instructions: Scout
"""


def _load(tmp_path: Path, models: str, model: str = 'custom') -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(_CONFIG.format(models=models, model=model))
    return (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )


@pytest.mark.parametrize('models', ['    models: [custom]', '    models: {custom: {}}'])
def test_list_and_mapping_normalize_to_the_same_shape(
    tmp_path: Path,
    models: str,
) -> None:
    config = _load(tmp_path, models)
    assert config.section(PROVIDERS).root['gateway'].models == {'custom': {}}


def test_models_are_open_when_omitted(tmp_path: Path) -> None:
    config = _load(tmp_path, '')
    assert config.section(PROVIDERS).root['gateway'].models is None


@pytest.mark.parametrize(
    'models',
    ['    models: []', '    models: {}', '    models: [other]'],
)
def test_explicit_models_are_an_allowlist(tmp_path: Path, models: str) -> None:
    with pytest.raises(ConfigError, match='does not list'):
        _load(tmp_path, models)


def test_config_overrides_reach_runtime_capabilities(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        '    models: {anthropic/claude-sonnet-5: {vision: false, cache: false}}',
        'anthropic/claude-sonnet-5',
    )
    configured = config.section(PROVIDERS).root['gateway']
    assert isinstance(configured, ProviderConfig)
    provider = _build_providers({'gateway': configured})[0]
    assert not provider.capabilities('anthropic/claude-sonnet-5').vision
    assert provider.capabilities('anthropic/claude-sonnet-5').documents
    assert not provider.caches('anthropic/claude-sonnet-5')


@pytest.mark.parametrize('key', ['vision', 'documents', 'cache_control'])
def test_removed_provider_capability_keys_give_migration_hint(
    tmp_path: Path,
    key: str,
) -> None:
    with pytest.raises(
        ConfigError,
        match=rf'providers.gateway.{key}: removed; capabilities follow the model',
    ):
        _load(tmp_path, f'    {key}: [custom]')


@pytest.mark.parametrize(
    'override',
    ['{vision: "yes"}', '{unknown: true}', '{cache: 1}'],
)
def test_overrides_require_known_boolean_fields(tmp_path: Path, override: str) -> None:
    with pytest.raises(ValidationError):
        _load(tmp_path, f'    models: {{custom: {override}}}')


def test_describe_lists_only_unknown_models_without_overrides(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        '    models: {custom: {}, overridden: {vision: false}, openai/gpt-5: {}}',
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: gateway (custom)' in PROVIDERS.describe(config)


@pytest.mark.parametrize(
    ('body', 'default_model'),
    [
        ('', 'custom'),
        ('    use: [gateway/custom]\n', 'gpt-5'),
        ('    use: [gateway/custom, gateway/gpt-5]\n', 'gpt-5'),
        (
            ('    use: [workstation/codex/main, gateway/custom]\n'),
            'gpt-5',
        ),
        (
            (
                '    subagents:\n'
                '      definitions:\n'
                '        shadow: {description: Child, instructions: Child, model: gateway/custom}\n'
            ),
            'gpt-5',
        ),
        (
            (
                'channels:\n'
                '  test:\n'
                '    kind: telegram\n'
                '    token: test\n'
                '    secret_token: test\n'
                '    agents: [scout]\n'
                '    router: {fallback: scout, model: gateway/custom}\n'
            ),
            'gpt-5',
        ),
        (
            (
                'api_keys:\n'
                '  test:\n'
                '    token: test\n'
                '    agents: [scout]\n'
                '    router: {fallback: scout, model: gateway/custom}\n'
            ),
            'gpt-5',
        ),
    ],
    ids=['defaults', 'agent', 'chain', 'mixed_chain', 'subagent', 'channel', 'api_key'],
)
def test_describe_includes_referenced_models_on_open_providers(
    tmp_path: Path,
    body: str,
    default_model: str,
) -> None:
    path = tmp_path / 'config.yaml'
    path.write_text(_CONFIG.format(models='', model=default_model) + body)
    config = (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: gateway (custom)' in PROVIDERS.describe(config)


def test_describe_deduplicates_references_and_ignores_media_models(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'config.yaml'
    path.write_text(
        _CONFIG.format(models='', model='custom')
        + '    use: [gateway/custom]\n'
        + 'profiles:\n  unused: [gateway/custom]\n'
        + 'tools:\n'
        + '  image: {kind: images, model: gateway/media}\n',
    )
    config = (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: gateway (custom)' in PROVIDERS.describe(config)


def test_describe_honors_overrides_for_referenced_unknown_models(
    tmp_path: Path,
) -> None:
    config = _load(tmp_path, '    models: {custom: {vision: false}}')
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: none' in PROVIDERS.describe(config)


def test_describe_does_not_classify_decision_models_as_chat_models(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'config.yaml'
    path.write_text(
        _CONFIG.format(
            models='  chooser: {type: decision, adapter: typesafe, api_key: test, models: [custom]}',
            model='gpt-5',
        )
        + """api_keys:
  decision:
    token: decision
    agents: [scout]
    router:
      engine: decision
      fallback: scout
      model: chooser/custom
  shadow:
    token: shadow
    agents: [scout]
    router:
      fallback: scout
      shadow: {model: chooser/custom}
""",
    )
    config = (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: none' in PROVIDERS.describe(config)


def test_describe_does_not_treat_agent_names_as_field_names(tmp_path: Path) -> None:
    path = tmp_path / 'config.yaml'
    path.write_text(
        _CONFIG.format(models='', model='gpt-5').replace('  scout:', '  tools:')
        + '    use: [gateway/custom]\n',
    )
    config = (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(
            HuginnConfig,
        )
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: gateway (custom)' in PROVIDERS.describe(config)


def test_runner_model_overrides_are_not_api_model_references(tmp_path: Path) -> None:
    path = tmp_path / 'config.yaml'
    path.write_text(
        _CONFIG.format(models='', model='gpt-5')
        + '    use: [{workstation/codex/main: gateway/runner-model}]\n',
    )
    config = (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(HuginnConfig)
    )
    assert PROVIDERS.describe is not None
    assert 'unknown capabilities: none' in PROVIDERS.describe(config)
