import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.providers import PROVIDERS
from app.core.config.registry import HuginnConfig, SectionRegistry
from app.features.agents.config import AGENTS
from app.features.assets.config import ASSETS
from app.features.mcp.config import MCP_SERVERS
from tests.helpers.muninn import SOURCE


def load(
    tmp_path: Path,
    sources: Mapping[str, object],
    agent_skills: Mapping[str, object],
) -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(
        json.dumps(
            {
                'version': 2,
                'providers': {'test': {'adapter': 'openai', 'api_key': 'test'}},
                'agents': {
                    'scout': {
                        'description': 'Research',
                        'instructions': 'Research',
                        'use': ['test/test'],
                        'assets': ['skills'] if agent_skills.get('enabled') else [],
                        'skills': {
                            key: value
                            for key, value in agent_skills.items()
                            if key != 'enabled'
                        },
                    },
                },
                'mcp_servers': {
                    'memory': {
                        'transport': 'http',
                        'url': 'https://memory.test',
                    },
                },
                'assets': {'sources': sources},
            },
        ),
    )
    return load_config(
        path,
        SectionRegistry((AGENTS, MCP_SERVERS, ASSETS, PROVIDERS)),
        environment={},
    )


def test_default_source_is_selected_without_an_agent_reference(tmp_path: Path) -> None:
    load(tmp_path, {'default': SOURCE}, {'enabled': True})


def test_named_source_needs_no_default(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        {'advisor': SOURCE},
        {'enabled': True, 'source': 'advisor'},
    )
    assert config.section(AGENTS).root['scout'].skills.source == 'advisor'


@pytest.mark.parametrize('enabled', [True, False])
def test_unknown_source_reference_fails_even_when_disabled(
    tmp_path: Path,
    enabled: bool,
) -> None:
    with pytest.raises(
        ConfigError,
        match=r'agents\.scout\.skills\.source: unknown source .missing',
    ):
        load(
            tmp_path,
            {'default': SOURCE},
            {'enabled': enabled, 'source': 'missing'},
        )


@pytest.mark.parametrize('sources', [{}, {'advisor': SOURCE}])
def test_enabled_skills_require_the_selected_default(
    tmp_path: Path,
    sources: Mapping[str, object],
) -> None:
    with pytest.raises(
        ConfigError,
        match=r'agents\.scout\.skills\.source: unknown source .default',
    ):
        load(tmp_path, sources, {'enabled': True})


def test_disabled_skills_need_no_source(tmp_path: Path) -> None:
    load(tmp_path, {}, {})
