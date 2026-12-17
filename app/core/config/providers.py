from typing import Annotated

from pydantic import BaseModel, Discriminator, RootModel, Tag

from app.contracts.runs import ExecutorSelection
from app.core.config.decision import DecisionProviderConfig
from app.core.config.llm import ProviderConfig
from app.core.config.registry import HuginnConfig, SectionSpec
from lib.llm.catalog import model_capabilities


def _type(value: object) -> str:
    # NOTE: supports both v1 (type: decision) and v2 (kind: decision) discriminators
    if isinstance(value, dict):
        if value.get('kind') == 'decision' or value.get('type') == 'decision':
            return 'decision'
        return 'llm'
    found = getattr(value, 'type', None)
    return 'llm' if found is None else str(found)


type AnyProviderConfig = Annotated[
    Annotated[ProviderConfig, Tag('llm')]
    | Annotated[DecisionProviderConfig, Tag('decision')],
    Discriminator(_type),
]


class ProviderConfigList(RootModel[dict[str, AnyProviderConfig]]):
    pass


def llm_providers(config: HuginnConfig) -> dict[str, ProviderConfig]:
    return {
        name: provider
        for name, provider in config.section(PROVIDERS).root.items()
        if isinstance(provider, ProviderConfig)
    }


def decision_providers(config: HuginnConfig) -> dict[str, DecisionProviderConfig]:
    return {
        name: provider
        for name, provider in config.section(PROVIDERS).root.items()
        if isinstance(provider, DecisionProviderConfig)
    }


def _referenced_chat_models(config: HuginnConfig) -> set[str]:
    models = set[str]()
    pending = list[object](
        section
        for name, section in config.sections.items()
        if name in ('defaults', 'agents', 'channels', 'api_keys')
    )
    while pending:
        node = pending.pop()
        if isinstance(node, BaseModel):
            if (
                isinstance(node, ExecutorSelection)
                or getattr(node, 'engine', None) == 'decision'
            ):
                continue
            if isinstance(model := getattr(node, 'model', None), str):
                models.add(model)
            if isinstance(use := getattr(node, 'use', None), tuple):
                models.update(entry for entry in use if isinstance(entry, str))
            pending.extend(
                getattr(node, field)
                for field in type(node).model_fields
                if field != 'shadow'
            )
        elif isinstance(node, dict):
            pending.extend(node.values())
        elif isinstance(node, (list, tuple)):
            pending.extend(node)
    if (profiles := config.sections.get('profiles')) is not None:
        for entries in profiles.model_dump().values():
            models.update(entry for entry in entries if isinstance(entry, str))
    return models


def _describe_providers(config: HuginnConfig) -> list[str]:
    llm = llm_providers(config)
    entries = ', '.join(
        f'{name} ({"any" if provider.models is None else ", ".join(provider.models)})'
        for name, provider in sorted(llm.items())
    )
    decisions = ', '.join(
        f'{name} ({", ".join(provider.models)})'
        for name, provider in sorted(decision_providers(config).items())
    )
    referenced = {name: set(provider.models or {}) for name, provider in llm.items()}
    for reference in _referenced_chat_models(config):
        name, separator, model = reference.partition('/')
        if separator and name in referenced:
            referenced[name].add(model)
    unknown = ', '.join(
        f'{name} ({", ".join(models)})'
        for name, provider in sorted(llm.items())
        if (
            models := [
                model
                for model in sorted(referenced[name])
                if model_capabilities(model) is None
                and not (provider.models or {}).get(model)
            ]
        )
    )
    return [
        f'providers: {entries or "none"}',
        f'decision providers: {decisions or "none"}',
        f'unknown capabilities: {unknown or "none"}',
    ]


PROVIDERS = SectionSpec(
    'providers',
    ProviderConfigList,
    describe=_describe_providers,
)
