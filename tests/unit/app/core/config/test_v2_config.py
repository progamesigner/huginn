from pathlib import Path

import pytest

from app.contracts.runs import ExecutorSelection
from app.core.config.exceptions import InvalidConfigError
from app.core.config.limits import LIMITS
from app.core.config.loader import load_config
from app.core.config.providers import PROVIDERS, decision_providers, llm_providers
from app.core.config.registry import SectionRegistry
from app.core.config.types import (
    parse_byte_size,
    parse_duration,
    parse_service_binding,
    validate_binding_expr,
)
from app.features.agents.config import (
    AGENTS,
)
from app.features.agents.config import (
    build_sections as agent_sections,
)
from app.features.runs.config import RUNNERS


def test_parse_duration_variants() -> None:
    assert parse_duration(30) == 30.0
    assert parse_duration(2.5) == 2.5
    assert parse_duration('500ms') == 0.5
    assert parse_duration('30s') == 30.0
    assert parse_duration('5m') == 300.0
    assert parse_duration('2h') == 7200.0
    assert parse_duration('7d') == 604800.0

    with pytest.raises(TypeError, match='boolean'):
        parse_duration(True)
    for bad in (0, -5, 'abc', '0s', '-1m'):
        with pytest.raises(ValueError, match='duration'):
            parse_duration(bad)


def test_parse_byte_size_variants() -> None:
    assert parse_byte_size(1024) == 1024
    assert parse_byte_size('512B') == 512
    assert parse_byte_size('2MB') == 2_000_000
    assert parse_byte_size('2MiB') == 2 * 1024 * 1024

    with pytest.raises(TypeError, match='boolean'):
        parse_byte_size(False)
    for bad in (0, -10, '2TB', 'nope'):
        with pytest.raises(ValueError, match='byte size'):
            parse_byte_size(bad)


def test_binding_expressions() -> None:
    assert validate_binding_expr('account.handle') == 'account.handle'
    assert validate_binding_expr('binding.muninn.user') == 'binding.muninn.user'
    assert validate_binding_expr('binding.gleipnir.owner') == 'binding.gleipnir.owner'
    assert validate_binding_expr('memory_scope') == 'memory_scope'

    assert parse_service_binding('memory_scope') == ('muninn', 'user')
    assert parse_service_binding('binding.gleipnir.owner') == ('gleipnir', 'owner')
    assert parse_service_binding('account.handle') is None

    with pytest.raises(ValueError, match='unknown binding expression'):
        validate_binding_expr('binding.bad')


def test_v2_config_includes_presets_limits_and_runner_without_model(
    tmp_path: Path,
) -> None:
    (tmp_path / 'providers.yaml').write_text(
        """
providers:
  openai:
    kind: openai
    api_key: { value_from: { env: OPENAI_API_KEY } }
    models: [gpt-5-mini]
  jev:
    kind: decision
    protocol: openai
    base_url: http://bifrost:8080/openai/v1/decisions
    api_key: { value_from: { env: BIFROST_API_KEY } }
    models: [typesafe/jev-1.13.0]
    timeout: 3s
""",
        encoding='utf-8',
    )
    (tmp_path / 'agents').mkdir()
    (tmp_path / 'agents' / 'dev.yaml').write_text(
        """
agents:
  dev:
    extends: base_tools
    description: Dev runner agent
    instructions: { file: prompts/dev.md }
    use: [workstation/codex/main, workstation/claude/main]
    claim_timeout: 45s
    turn_timeout: 15m
""",
        encoding='utf-8',
    )
    (tmp_path / 'huginn.yaml').write_text(
        """
version: 2
includes:
  - ./providers.yaml
  - ./agents/*.yaml

runners:
  workstation:
    token: runner-key

limits:
  max_run_depth: 4
  schedule_min_interval: 2m
  callback_max_ttl: 3d

presets:
  base_tools:
    tools:
      - websearch
      - name: fetch
        defaults: { max_chars: 10000 }

agents:
  assistant:
    extends: [base_tools]
    description: Primary assistant
    instructions: Be helpful.
    use: [openai/gpt-5-mini]
    turn_timeout: 5m
    tools:
      - name: fetch
        defaults: { max_chars: 20000 }
""",
        encoding='utf-8',
    )

    registry = SectionRegistry((PROVIDERS, RUNNERS, LIMITS, *agent_sections()))
    config = load_config(
        tmp_path / 'huginn.yaml',
        registry,
        environment={'OPENAI_API_KEY': 'k1', 'BIFROST_API_KEY': 'k2'},
    )

    assert llm_providers(config)['openai'].models == {'gpt-5-mini': {}}
    assert decision_providers(config)['jev'].timeout == 3.0
    assert (
        decision_providers(config)['jev'].url
        == 'http://bifrost:8080/openai/v1/decisions'
    )

    limits = config.section(LIMITS)
    assert limits.max_run_depth == 4
    assert limits.schedule_min_interval == 120.0
    assert limits.callback_max_ttl == 3 * 86400.0

    agents = config.section(AGENTS).root
    dev = agents['dev']
    assert dev.use == (
        ExecutorSelection(executor='workstation/codex/main'),
        ExecutorSelection(executor='workstation/claude/main'),
    )
    assert dev.claim_timeout == 45.0
    assert dev.turn_timeout == 900.0
    assert dev.instructions_file == 'prompts/dev.md'
    assert [t.name for t in dev.tools] == ['websearch', 'fetch']

    assistant = agents['assistant']
    assert assistant.use == ('openai/gpt-5-mini',)
    assert assistant.turn_timeout == 300.0
    fetch_tool = next(t for t in assistant.tools if t.name == 'fetch')
    assert fetch_tool.params == {'max_chars': 20000}


def test_presets_cycle_rejected(tmp_path: Path) -> None:
    (tmp_path / 'huginn.yaml').write_text(
        """
version: 2
presets:
  a:
    extends: b
  b:
    extends: a
agents:
  x:
    extends: a
    description: Test
    instructions: Hi
""",
        encoding='utf-8',
    )
    registry = SectionRegistry((PROVIDERS, RUNNERS, LIMITS, *agent_sections()))
    with pytest.raises(InvalidConfigError, match='presets cycle'):
        load_config(tmp_path / 'huginn.yaml', registry, environment={})


@pytest.mark.parametrize(
    ('header', 'expected'),
    [('', '(none)'), ('version: 1\n', '1'), ('version: 3\n', '3')],
)
def test_version_checked_before_includes(
    tmp_path: Path,
    header: str,
    expected: str,
) -> None:
    path = tmp_path / 'huginn.yaml'
    path.write_text(header + 'includes: [missing.yaml]\n')
    with pytest.raises(InvalidConfigError) as error:
        load_config(path, SectionRegistry(()))
    assert str(error.value) == f'unsupported config version {expected}; expected 2'
