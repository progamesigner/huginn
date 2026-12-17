import pytest
from pydantic import SecretStr

from lib.llm import ModelCapabilities, ModelRef, ProviderConfig, ProviderRegistry
from lib.llm.catalog import model_capabilities
from tests.helpers.logging import make_logger


@pytest.mark.parametrize(
    ('model', 'cache'),
    [
        ('claude-sonnet-5', True),
        ('anthropic/claude-sonnet-5', True),
        ('gpt-4o-mini', False),
        ('gpt-4.1-mini', False),
        ('gpt-5', False),
        ('openai/gpt-5.6-sol', False),
        ('o3-mini', False),
        ('o4-mini', False),
        ('gemini-3.8-flash', False),
        ('google/gemini-3.8-flash', False),
    ],
)
def test_catalog_matches_model_prefixes_and_gateway_names(
    model: str,
    cache: bool,
) -> None:
    assert model_capabilities(model) == ModelCapabilities(
        vision=True,
        documents=True,
        cache=cache,
    )


@pytest.mark.parametrize('model', ['custom', 'vendor/custom', 'gpt-image-1', 'tts-1'])
def test_catalog_does_not_guess_unknown_models(model: str) -> None:
    assert model_capabilities(model) is None


def test_overrides_win_field_by_field() -> None:
    provider = ProviderConfig(
        name='gateway',
        adapter='openai',
        api_key=SecretStr('test'),
        models=('anthropic/claude-sonnet-5', 'custom'),
        overrides={
            'anthropic/claude-sonnet-5': {'vision': False, 'cache': False},
            'custom': {'documents': True, 'cache': True},
        },
    )
    assert provider.capabilities('anthropic/claude-sonnet-5') == ModelCapabilities(
        documents=True,
    )
    assert not provider.caches('anthropic/claude-sonnet-5')
    assert provider.capabilities('custom') == ModelCapabilities(
        documents=True,
        cache=True,
    )
    assert provider.caches('custom')


def test_registry_accepts_any_model_when_models_are_absent() -> None:
    provider = ProviderConfig(name='open', adapter='openai', api_key=SecretStr('test'))
    registry = ProviderRegistry((provider,), logger=make_logger())
    assert registry.resolve(ModelRef(provider='open', model='custom')) is provider


def test_registry_rejects_models_outside_an_explicit_allowlist() -> None:
    provider = ProviderConfig(
        name='closed',
        adapter='openai',
        api_key=SecretStr('test'),
        models=(),
    )
    registry = ProviderRegistry((provider,), logger=make_logger())
    assert registry.resolve(ModelRef(provider='closed', model='gpt-5')) is None
