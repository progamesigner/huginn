import json
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any, cast

import pytest
import yaml
from pydantic import Field

from app.core.application import App
from app.core.config.compression import compress_defaults as _compress_defaults
from app.core.config.loader import load_config
from app.core.config.registry import SectionRegistry, SectionSpec
from app.core.config.schema import ConfigValue
from app.core.providers.bootstrap import BootstrapProvider
from app.providers import HuginnProvider
from tests.unit.app.core.config.test_command import _AnyEnvironment


def compress_defaults(
    document: dict[str, Any],
    sections: SectionRegistry,
) -> dict[str, Any]:
    return cast(dict[str, Any], _compress_defaults(document, sections))


def registry() -> SectionRegistry:
    return App().build(BootstrapProvider(), HuginnProvider()).resolve(SectionRegistry)


def test_compression_uses_model_defaults_and_preserves_loaded_sections(
    tmp_path: Path,
) -> None:
    sections = registry()
    document = {
        'version': 2,
        'defaults': {'model': 'p/chat', 'max_iterations': 10},
        'providers': {'p': {'adapter': 'openai', 'api_key': '${UNSET}'}},
        'agents': {
            'a': {'description': 'a', 'instructions': 'Help', 'claim_timeout': 45},
        },
        'blobs': {'retention': {'generated': '30d', 'inbound': None}},
        'tools': {
            'schedules': {'kind': 'schedules', 'executors': []},
            'image': {'kind': 'images', 'model': 'p/image', 'size': '1024x1024'},
        },
    }
    before = deepcopy(document)
    compressed = compress_defaults(document, sections)
    assert document == before
    assert 'claim_timeout' not in compressed['agents']['a']
    assert 'size' not in compressed['tools']['image']
    assert compressed['tools']['schedules']['executors'] == []
    assert compressed['defaults']['max_iterations'] == 10
    assert 'blobs' not in compressed
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(document))
    original = load_config(path, sections, _AnyEnvironment())
    path.write_text(yaml.safe_dump(compressed))
    assert load_config(path, sections, _AnyEnvironment()).sections == original.sections


def test_defaults_come_from_supplied_schema() -> None:
    class Example(ConfigValue):
        limit: Annotated[int, Field()] = 37
        values: Annotated[list[str], Field()] = Field(default_factory=list)

    sections = SectionRegistry((SectionSpec('example', Example),))
    assert compress_defaults({'example': {'limit': 37, 'values': []}}, sections) == {}
    assert compress_defaults({'example': {'limit': 36}}, sections) == {
        'example': {'limit': 36},
    }


def test_conditional_media_defaults_preserve_explicit_base_url(tmp_path: Path) -> None:
    data = {
        'version': 2,
        'providers': {'p': {'adapter': 'openai', 'api_key': 'key'}},
        'defaults': {'model': 'p/chat'},
        'agents': {'a': {'description': 'a', 'instructions': 'Help'}},
        'tools': {
            'image': {
                'kind': 'images',
                'model': 'image',
                'vendor': 'gemini',
                'api_key': 'key',
                'base_url': 'https://api.openai.com',
            },
        },
    }
    sections = registry()
    compressed = compress_defaults(data, sections)
    assert compressed['tools']['image']['base_url'] == 'https://api.openai.com'
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data))
    before = load_config(path, sections)
    path.write_text(yaml.safe_dump(compressed))
    assert load_config(path, sections).sections == before.sections


def test_executor_allowlists_keep_their_scope_when_a_runner_is_added(
    tmp_path: Path,
) -> None:
    data = {
        'version': 2,
        'providers': {'p': {'adapter': 'openai', 'api_key': 'key'}},
        'defaults': {'model': 'p/chat'},
        'agents': {'a': {'description': 'a', 'instructions': 'Help'}},
        'runners': {'r': {'token': 'r'}},
        'tools': {
            'work': {'kind': 'runs', 'executors': ['r/codex/main']},
            'schedule': {'kind': 'schedules', 'executors': []},
        },
        'api_keys': {
            'key': {
                'token': 'key',
                'agents': ['a'],
                'runs': {'executors': ['r/codex/main']},
            },
        },
    }
    sections = registry()
    compressed = compress_defaults(data, sections)
    assert compressed['tools'] == data['tools']
    assert compressed['api_keys'] == data['api_keys']
    data = dict[str, Any](data)
    for document in (data, compressed):
        document['runners']['future'] = {'token': 'new'}
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data))
    before = load_config(path, sections)
    path.write_text(yaml.safe_dump(compressed))
    assert load_config(path, sections).sections == before.sections


def test_callable_provider_discriminator_is_not_removed(tmp_path: Path) -> None:
    data = {
        'version': 2,
        'providers': {
            'p': {'adapter': 'openai', 'api_key': 'key'},
            'decision': {
                'type': 'decision',
                'adapter': 'typesafe',
                'api_key': 'key',
                'models': ['jev'],
            },
        },
        'defaults': {'model': 'p/chat'},
        'agents': {'a': {'description': 'a', 'instructions': 'Help'}},
    }
    sections = registry()
    compressed = compress_defaults(data, sections)
    assert compressed['providers']['decision']['type'] == 'decision'
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data))
    before = load_config(path, sections)
    path.write_text(yaml.safe_dump(compressed))
    assert load_config(path, sections).sections == before.sections


def test_example_default_comments_restore_equivalent_sections(tmp_path: Path) -> None:
    import re

    example = Path(__file__).resolve().parents[5] / 'huginn.example.yaml'
    text = example.read_text()
    restored = re.sub(r'^(\s*)# Default: ', r'\1', text, flags=re.MULTILINE)
    sections = registry()
    before_path = tmp_path / 'before.yaml'
    before_path.write_text(restored)
    before = load_config(before_path, sections, _AnyEnvironment())
    after = load_config(example, sections, _AnyEnvironment())
    assert before.sections == after.sections
    source = yaml.safe_load(text)
    assert compress_defaults(source, sections) == source


@pytest.mark.parametrize(
    ('default', 'value'),
    [
        (0.0, -0.0),
        (1, 1.0),
        (False, 0),
        (1e3, 1000.0),
        (2**100 + 1, 2**100),
        (2**100 + 1, 2**100 + 1),
        (float('nan'), float('nan')),
        (float('inf'), float('inf')),
    ],
)
def test_compression_compares_the_runtime_serialization(
    default: object,
    value: object,
) -> None:
    from pydantic import JsonValue

    class Example(ConfigValue):
        value: JsonValue = Field(default_factory=lambda: cast(JsonValue, default))

    sections = SectionRegistry((SectionSpec('example', Example),))
    compressed = compress_defaults({'example': {'value': value}}, sections)
    if type(default) is type(value) and json.dumps(default) == json.dumps(value):
        assert compressed == {}
    else:
        assert json.dumps(compressed['example']['value']) == json.dumps(value)
