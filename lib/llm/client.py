from collections.abc import AsyncIterator
from typing import Annotated, Literal, Protocol

from pydantic import Field, SecretStr
from structlog.stdlib import BoundLogger

from .catalog import model_capabilities
from .types import (
    CapabilityOverrides,
    CompletionChunk,
    CompletionRequest,
    LLMValue,
    ModelCapabilities,
    ModelRef,
)

type Adapter = Literal['openai', 'anthropic', 'gemini']


class ProviderConfig(LLMValue):
    name: Annotated[str, Field()]
    adapter: Annotated[Adapter, Field()]
    api_key: Annotated[SecretStr, Field()]
    models: Annotated[tuple[str, ...] | None, Field()] = None
    base_url: Annotated[str | None, Field()] = None
    overrides: Annotated[dict[str, CapabilityOverrides], Field()] = Field(
        default_factory=dict,
    )

    def caches(self, model: str) -> bool:
        return self.capabilities(model).cache

    def capabilities(self, model: str) -> ModelCapabilities:
        capabilities = model_capabilities(model) or ModelCapabilities()
        overrides = self.overrides.get(model, {})
        return ModelCapabilities(
            vision=overrides.get('vision', capabilities.vision),
            documents=overrides.get('documents', capabilities.documents),
            cache=overrides.get('cache', capabilities.cache),
        )


class LLMClient(Protocol):
    def stream(self, request: CompletionRequest) -> AsyncIterator[CompletionChunk]: ...


class ProviderRegistry:
    providers: dict[str, ProviderConfig]
    models: dict[str, tuple[ProviderConfig, ...]]

    def __init__(
        self,
        providers: tuple[ProviderConfig, ...],
        logger: BoundLogger,
    ) -> None:
        self.providers = {provider.name: provider for provider in providers}
        self.models = _index_models(providers, logger)

    def resolve(self, ref: ModelRef) -> ProviderConfig | None:
        if ref.provider is not None:
            provider = self.providers.get(ref.provider)
            if provider is None or (
                provider.models is not None and ref.model not in provider.models
            ):
                return None

            return provider

        match self.models.get(ref.model):
            case (provider,):
                return provider
            case _:
                return None


def _index_models(
    providers: tuple[ProviderConfig, ...],
    logger: BoundLogger,
) -> dict[str, tuple[ProviderConfig, ...]]:
    claims = {
        model: tuple(
            owner
            for owner in providers
            if owner.models is not None and model in owner.models
        )
        for provider in providers
        for model in provider.models or ()
    }

    for model, owners in sorted(claims.items()):
        if len(owners) > 1:
            logger.warning(
                'Model %r is claimed by several providers (%s); '
                'it can only be reached by naming one of them',
                model,
                ', '.join(owner.name for owner in owners),
            )

    return claims
