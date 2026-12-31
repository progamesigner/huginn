import json
from pathlib import Path

import httpx2
import pytest

from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.exts.speech import gemini as gemini_speech
from app.exts.speech import realtime as realtime_speech
from app.exts.transcription.clients import (
    GeminiTranscriptionClient,
    TranscriptionClient,
)
from app.features.channels.config import TRANSCRIPTION, TranscriptionConfig
from app.features.tools.config import TOOLS, _describe_tools
from app.features.tools.exceptions import (
    InvalidToolOverlayError,
    UnknownToolReferenceError,
)
from app.features.tools.images.config import ImageToolConfig
from app.features.tools.images.repositories import ImageRepository
from app.features.tools.speech import config as speech_settings
from app.features.tools.speech.config import SpeechToolConfig
from app.features.tools.speech.repositories import SpeechRepository
from app.providers import HuginnProvider
from tests.helpers.http import MockHTTP
from tests.helpers.logging import make_logger
from tests.helpers.realtime import FakeRealtime, reading
from tests.helpers.settings import app_with, make_settings

_CONFIG = """
version: 2
providers:
  media:
    adapter: openai
    api_key: provider-key
    models: [gpt-5-mini]
defaults:
  model: media/gpt-5-mini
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
        .resolve(HuginnConfig)
    )


def test_implicit_tools_use_defaults_and_appear_in_describe(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        _CONFIG + '    tools: [read_document, write_document, fetch, react]\n',
    )
    tools = config.section(TOOLS).root
    assert tools['fetch'].kind == 'fetch'
    assert 'fetch (fetch, implicit)' in _describe_tools(config)[0]
    assert 'read_document (read_document, implicit)' in _describe_tools(config)[0]


def test_declared_tools_override_implicit_kind(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        _CONFIG
        + """    tools: [fetch]
tools:
  fetch:
    kind: read_document
""",
    )
    assert config.section(TOOLS).root['fetch'].kind == 'read_document'
    assert 'fetch (read_document)' in _describe_tools(config)[0]
    assert 'implicit' not in _describe_tools(config)[0]


@pytest.mark.parametrize(
    ('name', 'message'),
    [
        ('unknown', "unknown tool 'unknown'"),
        ('websearch', "tool kind 'websearch' needs settings; declare it under tools"),
    ],
)
def test_unavailable_implicit_tools_explain_the_reference(
    tmp_path: Path,
    name: str,
    message: str,
) -> None:
    with pytest.raises(
        UnknownToolReferenceError,
        match=rf'agents.scout.tools\[1\].name: {message}',
    ):
        _load(tmp_path, _CONFIG + f'    tools: [read_document, {name}]\n')


@pytest.mark.parametrize('overlay', ['params', 'inject', 'bind'])
def test_implicit_tools_validate_overlays(tmp_path: Path, overlay: str) -> None:
    with pytest.raises(InvalidToolOverlayError, match='unknown parameter'):
        _load(
            tmp_path,
            _CONFIG
            + f'    tools:\n    - name: fetch\n      {overlay}: {{bogus: actor}}\n',
        )


@pytest.mark.parametrize('kind', ['images', 'speech', 'transcription'])
@pytest.mark.parametrize('adapter', ['openai', 'gemini'])
def test_media_inherits_provider_without_chat_allowlist(
    tmp_path: Path,
    kind: str,
    adapter: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(speech_settings, 'opus_encoder', lambda: 'opusenc')
    body = (
        'transcription:\n  model: media/media-model\n'
        if kind == 'transcription'
        else (
            f'tools:\n  generate:\n    kind: {kind}\n    model: media/media-model\n'
            + ('    voice: Kore\n' if kind == 'speech' else '')
        )
    )
    config = _load(
        tmp_path,
        _CONFIG.replace('adapter: openai', f'adapter: {adapter}') + body,
    )
    media = (
        config.section(TRANSCRIPTION)
        if kind == 'transcription'
        else config.section(TOOLS).root['generate']
    )
    assert isinstance(media, (TranscriptionConfig, ImageToolConfig, SpeechToolConfig))
    assert media.api_key is not None
    assert media.model == 'media-model'
    assert media.api_key.get_secret_value() == 'provider-key'
    assert (
        media.kind if isinstance(media, TranscriptionConfig) else media.vendor
    ) == adapter


@pytest.mark.parametrize('kind', ['images', 'speech', 'transcription'])
@pytest.mark.parametrize('field', ['api_key', 'base_url', 'vendor'])
def test_media_rejects_mixed_sources(tmp_path: Path, kind: str, field: str) -> None:
    field = 'kind' if kind == 'transcription' and field == 'vendor' else field
    value = {
        'api_key': 'other-key',
        'base_url': 'https://other.example',
        'vendor': 'openai',
        'kind': 'openai',
    }[field]
    if kind == 'transcription':
        body = f'transcription:\n  model: media/m\n  {field}: {value}\n'
        path = f'transcription.{field}'
    else:
        body = f'tools:\n  generate:\n    kind: {kind}\n    model: media/m\n    voice: Kore\n    {field}: {value}\n'
        path = f'tools.generate.{field}'
    with pytest.raises(ConfigError, match=rf'{path}: .*provider/model'):
        _load(tmp_path, _CONFIG + body)


@pytest.mark.parametrize('kind', ['images', 'speech', 'transcription'])
@pytest.mark.parametrize('provider', ['ghost', 'media'])
def test_media_rejects_unknown_or_unsupported_provider(
    tmp_path: Path,
    kind: str,
    provider: str,
) -> None:
    body = (
        f'transcription:\n  model: {provider}/m\n'
        if kind == 'transcription'
        else (f'tools:\n  generate:\n    kind: {kind}\n    model: {provider}/m\n')
    )
    path = 'transcription.model' if kind == 'transcription' else 'tools.generate.model'
    with pytest.raises(ConfigError, match=rf'{path}:'):
        _load(tmp_path, _CONFIG.replace('adapter: openai', 'adapter: anthropic') + body)


@pytest.mark.parametrize(
    'base_url',
    ['', 'https://proxy.example/prefix', 'https://proxy.example/prefix/v1/'],
)
async def test_openai_media_final_request_urls(
    tmp_path: Path,
    http: MockHTTP,
    base_url: str,
) -> None:
    text = (
        _CONFIG.replace(
            '    adapter: openai',
            f'    base_url: {base_url}\n    adapter: openai',
        )
        if base_url
        else _CONFIG
    )
    config = _load(
        tmp_path,
        text
        + """tools:
  image: {kind: images, model: media/image}
  voice: {kind: speech, model: media/tts, voice: alloy}
transcription:
  model: media/transcribe
""",
    )
    root = (
        base_url.rstrip('/').removesuffix('/v1')
        if base_url
        else 'https://api.openai.com'
    )
    image = http.post(f'{root}/v1/images/generations').mock(
        return_value=httpx2.Response(
            200,
            json={'data': [{'b64_json': 'iVBORw0KGgo='}]},
        ),
    )
    speech = http.post(f'{root}/v1/audio/speech').mock(
        return_value=httpx2.Response(200, content=b'audio'),
    )
    transcript = http.post(f'{root}/v1/audio/transcriptions').mock(
        return_value=httpx2.Response(200, json={'text': 'hi'}),
    )
    image_config = config.section(TOOLS).root['image']
    speech_config = config.section(TOOLS).root['voice']
    assert isinstance(image_config, ImageToolConfig)
    assert isinstance(speech_config, SpeechToolConfig)
    await ImageRepository(http.manager()).generate(image_config, 'draw', '1024x1024')
    await SpeechRepository(http.manager(), logger=make_logger()).synthesize(
        speech_config,
        'hi',
        'alloy',
    )
    transcription = config.section(TRANSCRIPTION)
    assert transcription.api_key is not None
    assert transcription.model is not None
    await TranscriptionClient(
        http.manager(),
        transcription.api_key,
        str(transcription.base_url or root),
        transcription.model,
    ).transcribe(b'audio', 'audio/ogg')
    for route in (image, speech, transcript):
        assert str(route.calls.last.request.url) == route.url
        assert (
            route.calls.last.request.headers['Authorization'] == 'Bearer provider-key'
        )
    assert json.loads(image.calls.last.request.content)['model'] == 'image'


@pytest.mark.parametrize('base_url', ['', 'https://proxy.example/prefix/v1beta/'])
async def test_gemini_media_final_request_urls(
    tmp_path: Path,
    http: MockHTTP,
    base_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(speech_settings, 'opus_encoder', lambda: 'opusenc')

    async def encode(data: bytes, *, sample_rate: int = 24000) -> bytes:
        return b'encoded'

    monkeypatch.setattr(gemini_speech, 'encode_opus', encode)
    text = _CONFIG.replace('adapter: openai', 'adapter: gemini')
    if base_url:
        text = text.replace('    adapter:', f'    base_url: {base_url}\n    adapter:')
    config = _load(
        tmp_path,
        text
        + """tools:
  image: {kind: images, model: media/models/image}
  voice: {kind: speech, model: media/models/tts, voice: Kore}
transcription:
  model: media/transcribe
""",
    )
    root = (
        base_url.rstrip('/').removesuffix('/v1beta')
        if base_url
        else 'https://generativelanguage.googleapis.com'
    )
    image = http.post(f'{root}/v1beta/models/image:generateContent').mock(
        return_value=httpx2.Response(
            200,
            json={
                'candidates': [
                    {
                        'content': {
                            'parts': [
                                {
                                    'inlineData': {
                                        'mimeType': 'image/png',
                                        'data': 'iVBORw0KGgo=',
                                    },
                                },
                            ],
                        },
                    },
                ],
            },
        ),
    )
    speech = http.post(f'{root}/v1beta/models/tts:generateContent').mock(
        return_value=httpx2.Response(
            200,
            json={
                'candidates': [
                    {
                        'content': {
                            'parts': [
                                {
                                    'inlineData': {
                                        'mimeType': 'audio/L16;rate=24000',
                                        'data': 'AAAAAA==',
                                    },
                                },
                            ],
                        },
                    },
                ],
            },
        ),
    )
    transcript = http.post(f'{root}/v1beta/interactions').mock(
        return_value=httpx2.Response(200, json={'steps': []}),
    )
    image_config = config.section(TOOLS).root['image']
    assert isinstance(image_config, ImageToolConfig)
    await ImageRepository(http.manager()).generate(image_config, 'draw', '1024x1024')
    transcription = config.section(TRANSCRIPTION)
    speech_config = config.section(TOOLS).root['voice']
    assert isinstance(speech_config, SpeechToolConfig)
    assert (
        await SpeechRepository(http.manager(), logger=make_logger()).synthesize(
            speech_config,
            'hi',
            'Kore',
        )
        == b'encoded'
    )
    assert transcription.api_key is not None
    assert transcription.model is not None
    await GeminiTranscriptionClient(
        http.manager(),
        transcription.api_key,
        str(transcription.base_url or root),
        transcription.model,
    ).transcribe(b'audio', 'audio/ogg')
    for route in (image, speech, transcript):
        assert str(route.calls.last.request.url) == route.url
        assert route.calls.last.request.headers['x-goog-api-key'] == 'provider-key'


def test_implicit_tools_keep_valid_overlays_and_default_settings(
    tmp_path: Path,
) -> None:
    config = _load(
        tmp_path,
        _CONFIG
        + """    tools:
    - name: read_document
      params: {limit: 1000}
      inject: {offset: 0}
    - name: fetch
      bind: {url: actor}
""",
    )
    tools = config.section(TOOLS).root
    assert tools['read_document'].model_dump()['max_chars'] == 8000
    assert tools['fetch'].model_dump()['max_chars'] == 40000


@pytest.mark.parametrize('kind', ['images', 'speech', 'transcription'])
def test_explicit_media_credentials_remain_valid(tmp_path: Path, kind: str) -> None:
    if kind == 'transcription':
        body = """transcription:
  kind: elevenlabs
  model: scribe_v2
  api_key: own-key
  base_url: https://explicit.example
"""
        config = _load(tmp_path, _CONFIG + body).section(TRANSCRIPTION)
    else:
        body = f"""tools:
  generate:
    kind: {kind}
    model: bare-model
    api_key: own-key
    base_url: https://explicit.example
""" + ('    voice: alloy\n' if kind == 'speech' else '')
        config = _load(tmp_path, _CONFIG + body).section(TOOLS).root['generate']
    assert isinstance(config, (TranscriptionConfig, ImageToolConfig, SpeechToolConfig))
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == 'own-key'
    assert str(config.base_url) == 'https://explicit.example/'


@pytest.mark.parametrize('model', ['/m', 'media/'])
def test_malformed_media_reference_names_the_field(tmp_path: Path, model: str) -> None:
    with pytest.raises(
        ConfigError,
        match=r'transcription\.model: .*must be provider/model',
    ):
        _load(tmp_path, _CONFIG + f'transcription:\n  model: {model}\n')


def test_media_rejects_decision_providers(tmp_path: Path) -> None:
    text = (
        _CONFIG.replace(
            '  media:\n',
            """  decide:
    type: decision
    adapter: typesafe
    api_key: decision-key
    models: [decision]
  media:
""",
        )
        + 'transcription:\n  model: decide/decision\n'
    )
    with pytest.raises(
        ConfigError,
        match=r"transcription\.model: unknown llm provider 'decide'",
    ):
        _load(tmp_path, text)


async def test_realtime_speech_goes_through_the_configured_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def encode(data: bytes, *, sample_rate: int = 24000) -> bytes:
        return b'encoded'

    monkeypatch.setattr(speech_settings, 'opus_encoder', lambda: 'opusenc')
    monkeypatch.setattr(realtime_speech, 'encode_opus', encode)
    async with FakeRealtime([reading('hi')]).running() as server:
        path = tmp_path / 'config.yaml'
        path.write_text(
            _CONFIG.replace(
                '    adapter: openai',
                f'    base_url: {server.base_url}/v1\n    adapter: openai',
            )
            + """tools:
  narrator:
    kind: speech
    model: media/openai/gpt-realtime-2.1-mini
    transport: realtime
    voice: alloy
""",
        )
        app = app_with(make_settings(config_file=path)).build(HuginnProvider())
        config = app.resolve(HuginnConfig).section(TOOLS).root['narrator']
        assert isinstance(config, SpeechToolConfig)
        audio = await app.resolve(SpeechRepository).synthesize(config, 'hi', 'alloy')

    assert audio == b'encoded'
    (request,) = server.requests
    assert request.path == '/v1/realtime?model=openai%2Fgpt-realtime-2.1-mini'
    assert request.headers['Authorization'] == 'Bearer provider-key'


def test_realtime_speech_with_another_format_names_the_tool(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r'(?s)narrator.*only opus output'):
        _load(
            tmp_path,
            _CONFIG
            + """tools:
  narrator:
    kind: speech
    model: media/gpt-realtime-2.1-mini
    transport: realtime
    voice: alloy
    format: mp3
""",
        )
