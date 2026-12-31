import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.contracts.runs import ExecutorSelection
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.auth.config import API_KEYS
from app.features.runs.config import RUNNERS
from app.features.runs.endpoints import ClaimRequest, CreateRunRequest, ResultRequest
from app.features.tools.config import TOOLS
from app.providers import HuginnProvider
from tests.helpers.settings import app_with, make_settings


def _load(tmp_path: Path, additions: Mapping[str, object]) -> HuginnConfig:
    path = tmp_path / 'config.yaml'
    path.write_text(
        json.dumps(
            {
                'version': 2,
                'providers': {'openai': {'adapter': 'openai', 'api_key': 'test'}},
                'defaults': {'model': 'openai/gpt-5-mini'},
                'agents': {'scout': {'description': 'Scout', 'instructions': 'Help'}},
                'runners': {'urd': {'token': 'runner-key'}},
                **additions,
            },
        ),
    )
    return (
        app_with(make_settings(config_file=path))
        .build(HuginnProvider())
        .resolve(HuginnConfig)
    )


def test_runner_only_needs_its_token(tmp_path: Path) -> None:
    config = _load(tmp_path, {})
    assert set(config.section(RUNNERS).root['urd'].model_dump()) == {'token'}
    assert RUNNERS.describe is not None
    assert 'urd' in RUNNERS.describe(config)[0]


@pytest.mark.parametrize('place', ['runtime', 'runs', 'schedules', 'api_key'])
@pytest.mark.parametrize(
    'executor',
    [
        'codex',
        'urd/codex',
        'urd//main',
        '/codex/main',
        'urd/codex/',
        'ghost/codex/main',
    ],
)
def test_every_configured_executor_validates_shape_and_runner(
    tmp_path: Path,
    place: str,
    executor: str,
) -> None:
    if place == 'runtime':
        data = {
            'agents': {
                'scout': {
                    'description': 'Scout',
                    'instructions': 'Help',
                    'use': [executor],
                },
            },
        }
        path = 'agents.scout.use'
    elif place == 'api_key':
        data = {
            'api_keys': {
                'web': {
                    'token': 'key',
                    'agents': ['scout'],
                    'runs': {'executors': [executor]},
                },
            },
        }
        path = 'api_keys.web.runs.executors'
    else:
        data = {'tools': {'work': {'kind': place, 'executors': [executor]}}}
        path = 'tools.work.executors'
    with pytest.raises(ConfigError, match=rf'{path}\[0\]'):
        _load(tmp_path, data)


def test_allowlists_default_to_all_and_empty_schedules_stay_native_only(
    tmp_path: Path,
) -> None:
    config = _load(
        tmp_path,
        {
            'tools': {
                'work': {'kind': 'runs'},
                'native': {'kind': 'schedules', 'executors': []},
                'any': {'kind': 'schedules'},
            },
            'api_keys': {'web': {'token': 'key', 'agents': ['scout'], 'runs': {}}},
        },
    )
    tools = config.section(TOOLS).root
    assert tools['work'].model_dump()['executors'] is None
    assert tools['any'].model_dump()['executors'] is None
    assert tools['native'].model_dump()['executors'] == ()
    runs = config.section(API_KEYS).root['web'].runs
    assert runs is not None
    assert runs.executors is None


@pytest.mark.parametrize('place', ['runtime', 'runs', 'schedules', 'api_key'])
def test_yaml_executor_entries_may_select_a_model(tmp_path: Path, place: str) -> None:
    choices = ['urd/codex/main', {'urd/claude/main': 'claude-sonnet-5'}]
    if place == 'runtime':
        data = {
            'agents': {
                'scout': {
                    'description': 'Scout',
                    'instructions': 'Help',
                    'use': choices,
                },
            },
        }
    elif place == 'api_key':
        data = {
            'api_keys': {
                'web': {
                    'token': 'key',
                    'agents': ['scout'],
                    'runs': {'executors': choices},
                },
            },
        }
    else:
        data = {'tools': {'work': {'kind': place, 'executors': choices}}}
    config = _load(tmp_path, data)
    section = (
        config.section(AGENTS).root['scout']
        if place == 'runtime'
        else config.section(API_KEYS).root['web'].runs
        if place == 'api_key'
        else config.section(TOOLS).root['work']
    )
    assert section is not None
    dumped = section.model_dump()
    if place == 'runtime':
        dumped['executors'] = dumped['use']
    assert dumped['executors'][1] == {
        'executor': 'urd/claude/main',
        'model': 'claude-sonnet-5',
    }


@pytest.mark.parametrize('body', [CreateRunRequest, ClaimRequest])
@pytest.mark.parametrize(
    'executor',
    ['codex', 'urd/codex', 'urd//main', 'urd/codex/', 'urd/codex/main/'],
)
def test_http_executor_names_require_nonempty_segments(
    body: type[CreateRunRequest | ClaimRequest],
    executor: str,
) -> None:
    with pytest.raises(ValidationError, match='executors'):
        body.model_validate(
            {'kind': 'work', 'executors': [executor]}
            if body is CreateRunRequest
            else {'executors': [executor]},
        )


def test_http_create_accepts_model_objects() -> None:
    body = CreateRunRequest.model_validate(
        {
            'kind': 'work',
            'executors': [
                'urd/codex/main',
                {'executor': 'urd/claude/main', 'model': 'sonnet'},
            ],
        },
    )
    assert body.model_dump()['executors'][1] == {
        'executor': 'urd/claude/main',
        'model': 'sonnet',
    }
    assert (
        ResultRequest.model_validate(
            {'status': 'failed', 'reason': 'rate_limited', 'scope': 'model'},
        ).model_dump()['scope']
        == 'model'
    )


def test_removed_runner_executors_have_a_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r'runners.urd.executors: removed;'):
        _load(
            tmp_path,
            {'runners': {'urd': {'token': 'key', 'executors': ['urd/codex/main']}}},
        )


def test_api_default_models_and_omitted_allowlist_reach_run_scope(
    tmp_path: Path,
) -> None:
    from app.features.auth.services import ApiKeyDirectory
    from app.features.runs.endpoints import _scope
    from tests.helpers.logging import make_logger

    config = _load(
        tmp_path,
        {
            'api_keys': {
                'all': {'token': 'all-key', 'agents': ['scout'], 'runs': {}},
                'modeled': {
                    'token': 'model-key',
                    'agents': ['scout'],
                    'runs': {'executors': [{'urd/codex/main': 'small'}]},
                },
            },
        },
    )
    directory = ApiKeyDirectory(config, logger=make_logger())
    client = directory.authenticate('all-key')
    assert client is not None
    assert _scope(client).executors is None
    client = directory.authenticate('model-key')
    assert client is not None
    scope = _scope(client)
    assert scope.executors == frozenset({'urd/codex/main'})
    selected = scope.select('urd/codex/main')
    assert isinstance(selected, ExecutorSelection)
    assert selected.model_dump() == {
        'executor': 'urd/codex/main',
        'model': 'small',
    }


def test_schedules_default_scope_and_explicit_empty_allowlist() -> None:
    from unittest.mock import MagicMock

    from app.features.agents.entities import TurnScope
    from app.features.tools.schedules.tool import SchedulesTool, SchedulesToolConfig

    turn = TurnScope(agent='scout', actor='user:1', channel='test', chat='1')
    all_runners = SchedulesTool(
        MagicMock(),
        SchedulesToolConfig(kind='schedules'),
        turn,
    )
    native_only = SchedulesTool(
        MagicMock(),
        SchedulesToolConfig(kind='schedules', executors=()),
        turn,
    )
    assert all_runners.scope.executors is None
    assert native_only.scope.executors == frozenset()


@pytest.mark.parametrize('place', ['runtime', 'runs', 'schedules', 'api_key'])
def test_config_rejects_exact_duplicate_executor_model_pairs(
    tmp_path: Path,
    place: str,
) -> None:
    choices = [{'urd/claude/main': 'opus'}, {'urd/claude/main': 'opus'}]
    if place == 'runtime':
        data = {
            'agents': {
                'scout': {
                    'description': 'Scout',
                    'instructions': 'Help',
                    'use': choices,
                },
            },
        }
    elif place == 'api_key':
        data = {
            'api_keys': {
                'web': {
                    'token': 'key',
                    'agents': ['scout'],
                    'runs': {'executors': choices},
                },
            },
        }
    else:
        data = {'tools': {'work': {'kind': place, 'executors': choices}}}
    with pytest.raises(ValidationError, match='duplicate executor/model'):
        _load(tmp_path, data)
    choices[1]['urd/claude/main'] = 'sonnet'
    _load(tmp_path, data)


@pytest.mark.parametrize('modeled', [True, False])
def test_http_and_run_spec_reject_exact_duplicate_pairs(modeled: bool) -> None:
    from app.features.runs.entities import RunSpec

    pair = (
        {'executor': 'urd/claude/main', 'model': 'opus'}
        if modeled
        else 'urd/claude/main'
    )
    body = {'kind': 'work', 'executors': [pair, pair], 'payload': {}}
    for model in (CreateRunRequest, RunSpec):
        with pytest.raises(ValidationError, match='duplicate executor/model'):
            model.model_validate_json(json.dumps(body))


def test_plain_name_and_null_model_are_the_same_pair() -> None:
    from app.features.runs.entities import RunSpec

    with pytest.raises(ValidationError, match='duplicate executor/model'):
        RunSpec.model_validate_json(
            '{"kind":"work","payload":{},"executors":["urd/claude/main",{"executor":"urd/claude/main","model":null}]}',
        )


@pytest.mark.parametrize('first_model', [None, 'opus'])
def test_first_allowlist_entry_controls_the_default_model(
    tmp_path: Path,
    first_model: str | None,
) -> None:
    from unittest.mock import MagicMock

    from app.core.executors import executor_selection
    from app.features.agents.entities import TurnScope
    from app.features.auth.services import ApiKeyDirectory
    from app.features.runs.endpoints import _scope
    from app.features.tools.runs.tool import build_runs
    from app.features.tools.schedules.tool import SchedulesTool, SchedulesToolConfig
    from tests.helpers.logging import make_logger

    name = 'urd/claude/main'
    choices = [name if first_model is None else {name: first_model}, {name: 'sonnet'}]
    config = _load(
        tmp_path,
        {
            'tools': {
                'work': {'kind': 'runs', 'executors': choices},
                'schedule': {'kind': 'schedules', 'executors': choices},
            },
            'api_keys': {
                'web': {
                    'token': 'key',
                    'agents': ['scout'],
                    'runs': {'executors': choices},
                },
            },
        },
    )
    client = ApiKeyDirectory(config, logger=make_logger()).authenticate('key')
    assert client is not None
    turn = TurnScope(agent='scout', actor='user:1', channel='test', chat='1')
    runs = build_runs(MagicMock(), config.section(TOOLS).root['work'], turn)
    schedule_config = config.section(TOOLS).root['schedule']
    assert isinstance(schedule_config, SchedulesToolConfig)
    schedules = SchedulesTool(MagicMock(), schedule_config, turn)
    for scope in (_scope(client), runs.scope, schedules.scope):
        assert executor_selection(scope.select(name)).model == first_model
