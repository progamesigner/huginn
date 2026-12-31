import json
import re
from pathlib import Path
from typing import Any, cast

import pytest

from app.core.config.compression import compress_defaults
from app.core.config.exceptions import ConfigError
from app.core.config.llm import ProviderConfig as LLMProviderConfig
from app.core.config.loader import load_config
from app.core.config.providers import PROVIDERS
from app.core.config.registry import HuginnConfig, SectionRegistry
from app.features.agents.config import AGENTS, DEFAULTS, resolve_agent_selection
from app.features.agents.entities import resolve_budget
from app.features.tools.config import TOOLS
from lib.llm import ProviderConfig as RuntimeProviderConfig
from tests.helpers.v013_config import LegacyConfig
from tests.unit.app.core.config.test_compression import registry
from tests.unit.app.core.config.test_upgrade import document, upgrade_config


def current(
    tmp_path: Path,
    data: dict[str, Any],
    sections: SectionRegistry | None = None,
) -> HuginnConfig:
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(data))
    return load_config(path, registry() if sections is None else sections)


def test_compression_preserves_preset_override_in_loader(tmp_path: Path) -> None:
    data = dict[str, Any](version=2, **document())
    data['defaults'] = {'model': 'p/chat'}
    data['presets'] = {'slow': {'claim_timeout': 90}}
    data['agents']['a'].update(extends='slow', claim_timeout=45)
    sections = registry()
    before = current(tmp_path, data, sections)
    compressed = compress_defaults(data, sections)
    assert (
        current(tmp_path, cast(dict[str, Any], compressed), sections).sections
        == before.sections
    )
    assert before.section(AGENTS).root['a'].claim_timeout == 45


def test_legacy_preset_execution_overrides_error_instead_of_guessing() -> None:
    data = document()
    data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
    data['presets'] = {
        'slow': {
            'runtime': {
                'kind': 'runner',
                'executors': ['r/codex/main'],
                'claim_timeout': 90,
            },
        },
    }
    data['agents']['a'].update(extends='slow', runtime={'claim_timeout': 45})
    with pytest.raises(ConfigError, match=r'^agents\.a\.extends:'):
        upgrade_config(data)


@pytest.mark.parametrize('explicit', [False, True])
def test_omitted_capability_lists_keep_v013_disabled_flags(
    tmp_path: Path,
    explicit: bool,
) -> None:
    data = document()
    data['providers']['p']['models'] = ['claude-sonnet-5']
    data['defaults']['model'] = 'claude-sonnet-5'
    if explicit:
        data['providers']['p']['vision'] = ['claude-sonnet-5']
    legacy = LegacyConfig.load(data)
    after = current(tmp_path, upgrade_config(data))
    provider = after.section(PROVIDERS).root['p']
    assert isinstance(provider, LLMProviderConfig)
    assert provider.models is not None
    runtime = RuntimeProviderConfig(
        name='p',
        adapter=provider.adapter,
        api_key=provider.api_key,
        models=tuple(provider.models),
        overrides=provider.models,
    )
    assert runtime.capabilities('claude-sonnet-5') == legacy.providers[
        'p'
    ].capabilities('claude-sonnet-5')


@pytest.mark.parametrize('fallback', [False, True])
def test_null_runtime_model_inherits_v013_agent_selection(
    tmp_path: Path,
    fallback: bool,
) -> None:
    data = document()
    data['providers']['p']['models'].append('other')
    data['agents']['a']['model'] = 'other'
    if fallback:
        data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
        data['agents']['a']['runtime'] = {
            'kind': 'runner',
            'executors': ['r/codex/main'],
        }
        data['agents']['a']['fallback'] = {'kind': 'api', 'model': None}
    else:
        data['agents']['a']['runtime'] = {'kind': 'api', 'model': None}
    legacy = LegacyConfig.load(data)
    after = current(tmp_path, upgrade_config(data))
    selected = resolve_agent_selection(
        after.section(AGENTS).root['a'],
        after.section(DEFAULTS),
    )
    assert selected == legacy.selection('a', fallback=fallback)


@pytest.mark.parametrize('kind', ['runs', 'schedules'])
@pytest.mark.parametrize('field', ['params', 'inject'])
def test_executor_tool_overlays_keep_the_legacy_runner_target(
    tmp_path: Path,
    kind: str,
    field: str,
) -> None:
    data = document()
    data['runners'] = {'box': {'token': 'key', 'executors': ['codex']}}
    data['tools'] = {'work': {'kind': kind, 'executors': ['codex']}}
    data['agents']['a']['tools'] = [{'name': 'work', field: {'executor': 'codex'}}]
    legacy = LegacyConfig.load(data)
    upgraded = upgrade_config(data, rename_executors=True)
    after = current(tmp_path, upgraded)
    ref = after.section(AGENTS).root['a'].tools[0]
    old_executor = getattr(legacy.agents['a'].tools[0], field)['executor']
    selected = getattr(ref, field)['executor']
    assert selected == f'box/{old_executor}/default'
    assert selected in after.section(TOOLS).root['work'].model_dump()['executors']


@pytest.mark.parametrize('fallback', [False, True])
def test_bare_subagent_model_uses_v013_parent_provider(
    tmp_path: Path,
    fallback: bool,
) -> None:
    data = document()
    data['providers']['p']['models'].append('child')
    data['providers']['q'] = {'adapter': 'openai', 'api_key': 'q', 'models': ['child']}
    data['agents']['a'].update(
        provider='p',
        model='chat',
        subagents={
            'definitions': {
                'c': {'description': 'Child', 'instructions': 'Help', 'model': 'child'},
            },
        },
    )
    if fallback:
        data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
        data['agents']['a']['runtime'] = {
            'kind': 'runner',
            'executors': ['r/codex/main'],
        }
        data['agents']['a']['fallback'] = {
            'kind': 'api',
            'provider': 'q',
            'model': 'child',
        }
    legacy = LegacyConfig.load(data)
    if fallback:
        from app.core.config.upgrade import upgrade_models

        qualified = cast(dict[str, Any], upgrade_models(data))
        selected = qualified['agents']['a']['subagents']['definitions']['c']['model']
        with pytest.raises(ConfigError, match=r'agents.a.compaction_model'):
            upgrade_config(data)
    else:
        after = current(tmp_path, upgrade_config(data))
        selected = after.section(AGENTS).root['a'].subagents.definitions['c'].model
    expected = legacy.child_selection('a', 'c', fallback=fallback)
    assert selected == f'{expected.provider}/{expected.model}'


def test_runtime_budget_does_not_replace_inherited_v013_fallback_budget(
    tmp_path: Path,
) -> None:
    data = document()
    data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
    data['agents']['a'].update(
        turn_timeout=300,
        runtime={'kind': 'runner', 'executors': ['r/codex/main'], 'turn_timeout': 600},
        fallback={'kind': 'api'},
    )
    legacy = LegacyConfig.load(data)
    after = current(tmp_path, upgrade_config(data))
    agent = after.section(AGENTS).root['a']
    budget = resolve_budget(agent, after.section(DEFAULTS))
    assert (
        budget.turn_timeout
        == legacy.budget('a').turn_timeout
        == legacy.budget('a', fallback=True).turn_timeout
    )


@pytest.mark.parametrize(
    'field',
    ['turn_timeout', 'tool_timeout', 'max_iterations', 'max_completion_tokens'],
)
def test_different_effective_fallback_budgets_error_at_exact_path(field: str) -> None:
    data = document()
    data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
    data['agents']['a'].update(
        {
            field: 100,
            'runtime': {'kind': 'runner', 'executors': ['r/codex/main']},
            'fallback': {'kind': 'api', field: 200},
        },
    )
    legacy = LegacyConfig.load(data)
    assert getattr(legacy.budget('a'), field) != getattr(
        legacy.budget('a', fallback=True),
        field,
    )
    with pytest.raises(ConfigError, match=rf'^agents\.a\.fallback\.{field}:'):
        upgrade_config(data)


@pytest.mark.parametrize('field', ['inject', 'bind'])
def test_mcp_shapes_report_the_original_agent_consumer_path(field: str) -> None:
    data = document()
    data['mcp_servers'] = {
        'memory': {'transport': 'http', 'url': 'https://memory.test'},
    }
    data['agents']['a']['mcp'] = [{'server': 'memory', field: []}]
    path = f'agents.a.mcp[0].{field}'
    with pytest.raises(ConfigError, match=rf'^{re.escape(path)}: expected a mapping$'):
        upgrade_config(data)


def test_tool_only_preset_does_not_block_legacy_model_conversion(
    tmp_path: Path,
) -> None:
    data = document()
    data['presets'] = {'tools': {'tools': []}}
    data['agents']['a'].update(extends='tools', provider='p', model='chat')
    legacy = LegacyConfig.load(data)
    after = current(tmp_path, upgrade_config(data))
    assert resolve_agent_selection(
        after.section(AGENTS).root['a'],
        after.section(DEFAULTS),
    ) == legacy.selection('a')


def test_ignored_v013_runtime_model_override_errors_instead_of_switching_parent() -> (
    None
):
    data = document()
    data['providers']['q'] = {'adapter': 'openai', 'api_key': 'q', 'models': ['other']}
    data['agents']['a'].update(
        provider='p',
        model='chat',
        runtime={'kind': 'api', 'provider': 'q', 'model': 'other'},
    )
    legacy = LegacyConfig.load(data)
    assert legacy.selection('a').provider == 'p'
    with pytest.raises(ConfigError, match=r'^agents\.a\.runtime\.model:'):
        upgrade_config(data)


def test_equivalent_fallback_budget_values_use_v013_defaults(tmp_path: Path) -> None:
    data = document()
    data['runners'] = {'r': {'token': 'key', 'executors': ['r/codex/main']}}
    data['agents']['a'].update(
        runtime={'kind': 'runner', 'executors': ['r/codex/main']},
        fallback={
            'kind': 'api',
            'turn_timeout': '5m',
            'tool_timeout': 60,
            'max_iterations': 10,
        },
    )
    legacy = LegacyConfig.load(data)
    assert legacy.budget('a') == legacy.budget('a', fallback=True)
    after = current(tmp_path, upgrade_config(data))
    actual = resolve_budget(after.section(AGENTS).root['a'], after.section(DEFAULTS))
    assert actual.turn_timeout == legacy.budget('a', fallback=True).turn_timeout
    assert actual.tool_timeout == legacy.budget('a', fallback=True).tool_timeout
    assert actual.max_iterations == legacy.budget('a', fallback=True).max_iterations


@pytest.mark.parametrize('section', ['assets', 'skills'])
def test_bad_asset_mcp_bindings_name_the_source(section: str) -> None:
    data = document()
    data['mcp_servers'] = {
        'memory': {'transport': 'http', 'url': 'https://memory.test'},
    }
    source = {'kind': 'mcp', 'server': 'memory', 'inject': []}
    data[section] = {'sources': {'advisor': source}}
    path = f'{section}.sources.advisor.inject'
    with pytest.raises(ConfigError, match=rf'^{re.escape(path)}: expected a mapping$'):
        upgrade_config(data)


def test_preset_parent_selection_must_not_be_guessed_for_subagents() -> None:
    data = document()
    data['providers']['q'] = {
        'adapter': 'openai',
        'api_key': 'q',
        'models': ['chat', 'child'],
    }
    data['providers']['p']['models'].append('child')
    data['presets'] = {'parent': {'provider': 'q', 'model': 'chat'}}
    data['agents']['a'].update(
        extends='parent',
        subagents={
            'definitions': {
                'c': {'description': 'Child', 'instructions': 'Help', 'model': 'child'},
            },
        },
    )
    with pytest.raises(
        ConfigError,
        match=r'^agents\.a\.subagents\.definitions\.c\.model:',
    ):
        upgrade_config(data)


def test_ignored_runtime_provider_error_points_to_the_original_field() -> None:
    data = document()
    data['providers']['q'] = {'adapter': 'openai', 'api_key': 'q', 'models': ['chat']}
    data['agents']['a'].update(
        provider='p',
        model='chat',
        runtime={'kind': 'api', 'provider': 'q'},
    )
    legacy = LegacyConfig.load(data)
    assert legacy.selection('a').provider == 'p'
    with pytest.raises(ConfigError, match=r'^agents\.a\.runtime\.provider:'):
        upgrade_config(data)
