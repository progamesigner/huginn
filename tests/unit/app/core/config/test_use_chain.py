from pathlib import Path

import pytest

from app.contracts.runs import ExecutorSelection
from app.core.config.exceptions import ConfigError
from app.features.agents.config import AGENTS, DefaultsConfig, resolve_agent_selection
from tests.unit.app.core.config.test_executor_config import _load


def test_profiles_and_inline_chains_resolve_identically(tmp_path: Path) -> None:
    entries = ['openai/gpt-5-mini', {'urd/codex/main': 'fast'}, 'urd/claude/main']
    config = _load(
        tmp_path,
        {
            'profiles': {'balanced': entries},
            'agents': {
                name: {'description': name, 'instructions': 'Help', 'use': use}
                for name, use in [('profile', 'balanced'), ('inline', entries)]
            },
        },
    )
    agents = config.section(AGENTS).root
    assert (
        agents['profile'].use
        == agents['inline'].use
        == (
            'openai/gpt-5-mini',
            ExecutorSelection(executor='urd/codex/main', model='fast'),
            ExecutorSelection(executor='urd/claude/main'),
        )
    )
    assert (
        resolve_agent_selection(agents['inline'], DefaultsConfig()).model
        == 'gpt-5-mini'
    )


@pytest.mark.parametrize(
    'use',
    [[], 'missing', ['ghost/model'], ['urd/codex'], [{'openai/gpt-5-mini': 'fast'}]],
)
def test_invalid_chain_has_field_path(tmp_path: Path, use: object) -> None:
    with pytest.raises(ConfigError, match=r'agents\.scout\.use'):
        _load(
            tmp_path,
            {
                'agents': {
                    'scout': {'description': 's', 'instructions': 'i', 'use': use},
                },
            },
        )


def test_provider_runner_names_must_be_disjoint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'providers.openai.*runners.openai'):
        _load(tmp_path, {'runners': {'openai': {'token': 'r'}}})


def test_omitted_use_resolves_default(tmp_path: Path) -> None:
    agent = _load(tmp_path, {}).section(AGENTS).root['scout']
    assert agent.use == ('openai/gpt-5-mini',)
    with pytest.raises(ConfigError, match=r'agents\.scout\.use'):
        _load(tmp_path, {'defaults': {}})


@pytest.mark.parametrize('field', ['model', 'runtime', 'fallback'])
def test_removed_agent_keys_point_to_use(tmp_path: Path, field: str) -> None:
    with pytest.raises(ConfigError, match=rf'agents.scout.{field}:.*use'):
        _load(
            tmp_path,
            {
                'agents': {
                    'scout': {'description': 's', 'instructions': 'i', field: 'old'},
                },
            },
        )


def test_runner_only_model_selection_uses_defaults(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        {
            'agents': {
                'scout': {
                    'description': 's',
                    'instructions': 'i',
                    'use': ['urd/codex/main'],
                },
            },
        },
    )
    ref = resolve_agent_selection(
        config.section(AGENTS).root['scout'],
        DefaultsConfig(model='openai/fallback'),
    )
    assert ref.provider == 'openai'
    assert ref.model == 'fallback'


@pytest.mark.parametrize(
    'profiles',
    [
        [],
        {'empty': []},
        {'nested': 'other'},
        {'bad': ['ghost/model']},
        {'bad': [{'urd/codex/main': ''}]},
    ],
)
def test_invalid_profiles_are_rejected_at_their_path(
    tmp_path: Path,
    profiles: object,
) -> None:
    with pytest.raises(ConfigError, match='profiles'):
        _load(tmp_path, {'profiles': profiles})


def test_executor_model_may_be_unset_as_in_executor_lists(tmp_path: Path) -> None:
    config = _load(tmp_path, {'profiles': {'unset': [{'urd/codex/main': None}]}})
    assert config.sections['profiles'].model_dump() == {
        'unset': (ExecutorSelection(executor='urd/codex/main').model_dump(),),
    }


def test_unused_profile_api_model_membership_is_validated(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'profiles\.unused\[0\].*does not list'):
        _load(
            tmp_path,
            {
                'providers': {
                    'openai': {
                        'adapter': 'openai',
                        'api_key': 't',
                        'models': ['known'],
                    },
                },
                'defaults': {'model': 'openai/known'},
                'profiles': {'unused': ['openai/unknown']},
            },
        )


def test_decision_provider_cannot_share_a_runner_name(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'providers\.choice.*runners\.choice'):
        _load(
            tmp_path,
            {
                'providers': {
                    'openai': {'adapter': 'openai', 'api_key': 't'},
                    'choice': {
                        'type': 'decision',
                        'adapter': 'typesafe',
                        'api_key': 't',
                        'models': ['jev'],
                    },
                },
                'runners': {'choice': {'token': 'runner'}},
            },
        )


@pytest.mark.parametrize('section', ['channels', 'api_keys'])
def test_removed_router_allowed_has_migration_hint(
    tmp_path: Path,
    section: str,
) -> None:
    credentials = {
        'token': 'test',
        'agents': ['scout'],
        'router': {'fallback': 'scout', 'allowed': ['scout']},
    }
    if section == 'channels':
        credentials.update(kind='telegram', secret_token='test')
    with pytest.raises(
        ConfigError,
        match=rf'{section}\.test\.router\.allowed:.*agents list',
    ):
        _load(tmp_path, {section: {'test': credentials}})
