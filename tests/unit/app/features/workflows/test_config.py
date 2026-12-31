from pathlib import Path

import pytest
import yaml
from pydantic import JsonValue, ValidationError

from app.core.config.exceptions import ConfigError
from app.core.config.loader import load_config
from app.core.config.registry import HuginnConfig
from app.features.workflows.config import WORKFLOWS, WorkflowsConfig
from tests.unit.app.core.config.test_compression import registry

LIBRARY = dict[str, JsonValue]({'default': {'kind': 'filesystem', 'root': 'assets'}})


def load(
    tmp_path: Path,
    workflows: JsonValue = None,
    sources: JsonValue = LIBRARY,
    mcp_servers: JsonValue = None,
    **agent: JsonValue,
) -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(
        yaml.safe_dump(
            {
                'version': 2,
                'providers': {
                    'p': {'adapter': 'openai', 'api_key': 'k', 'models': ['chat']},
                },
                'defaults': {'model': 'p/chat'},
                'mcp_servers': mcp_servers or {},
                'agents': {
                    'a': {
                        'description': 'a',
                        'instructions': 'Help',
                        'subagents': {
                            'definitions': {
                                'w': {'description': 'w', 'instructions': 'Work'},
                            },
                        },
                        **agent,
                    },
                },
                **(
                    {}
                    if workflows is None
                    else {'workflows': workflows, 'assets': {'sources': sources}}
                ),
            },
        ),
    )
    return load_config(path, registry())


def test_workflows_are_off_until_an_agent_is_listed(tmp_path: Path) -> None:
    config = load(tmp_path)
    assert config.section(WORKFLOWS) == WorkflowsConfig()
    assert not config.section(WORKFLOWS).agents
    assert WORKFLOWS.describe is not None
    assert WORKFLOWS.describe(config) == []

    config = load(tmp_path, {'agents': ['a'], 'timeout': '2m'})
    assert config.section(WORKFLOWS).timeout == 120
    assert WORKFLOWS.describe(config) == [
        (
            'workflows: agents=a source=default max_steps=10 max_concurrency=3 timeout=120s '
            'max_llm_calls=40 max_tool_calls=60 max_tokens=400000'
        ),
    ]


def test_an_unknown_agent_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"workflows\.agents\[0\].*'ghost'"):
        load(tmp_path, {'agents': ['ghost']})


def test_an_agent_without_subagents_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'workflows\.agents\[0\].*subagents'):
        load(tmp_path, {'agents': ['a']}, subagents={})


def test_a_listed_model_must_exist(tmp_path: Path) -> None:
    load(tmp_path, {'agents': ['a'], 'models': ['p/chat']})
    with pytest.raises(ConfigError, match=r'workflows\.models\[0\]'):
        load(tmp_path, {'agents': ['a'], 'models': ['p/costly']})


@pytest.mark.parametrize(
    'limits',
    [
        {'max_steps': 0},
        {'max_concurrency': 0},
        {'timeout': 5},
        {'max_output_chars': 10},
        {'max_llm_calls': 0},
        {'max_tool_calls': 0},
        {'max_tokens': 0},
        {'max_completion_tokens': 0},
        {'unknown': 1},
    ],
)
def test_ceilings_are_checked(limits: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        WorkflowsConfig.model_validate(limits)


def test_the_source_must_exist_and_say_where_workflows_are(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"workflows.source: unknown .* 'team'"):
        load(tmp_path, {'agents': ['a'], 'source': 'team'})
    assert load(tmp_path, {'source': 'team'}).section(WORKFLOWS).source == 'team'

    source = dict[str, JsonValue]({'kind': 'mcp', 'server': 'memory'})
    server = dict[str, JsonValue](transport='http', url='https://memory.example')
    with pytest.raises(ConfigError, match=r'list_tool, read_tool, globs\.workflow'):
        load(
            tmp_path,
            {'agents': ['a']},
            {'default': source},
            mcp_servers={'memory': server},
        )
