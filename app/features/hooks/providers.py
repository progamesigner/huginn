from collections.abc import Mapping
from typing import override

from pydantic import JsonValue

from app.core.config.registry import HuginnConfig
from app.core.providers.http import HTTPClientProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.config import AGENTS, AgentConfigList
from app.features.agents.contracts import EventHooks, ToolGate
from app.features.agents.entities import TurnScope
from app.features.agents.providers import AgentProvider
from app.features.mcp.providers import MCPProvider
from app.features.permissions.contracts import (
    DocumentServiceContract,
    HookDisclosureServiceContract,
)
from app.features.permissions.providers import PermissionProvider
from lib.container import ContainerContract, ProviderContract
from lib.http import HTTPClientContract
from lib.mcp import MCPClientContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import (
    DOCUMENT_HOOKS,
    HOOKS,
    DocumentHooksConfig,
    HookConfigList,
)
from .entities import cleaned_hooks
from .sources.configured import ConfiguredHookSource, HookDocuments


class _Disclosure(HookDisclosureServiceContract):
    def __init__(self, content: bool) -> None:
        self.content = content

    @override
    def receives(self) -> str:
        events = (
            'the event, tool name, arguments, results and replies'
            if self.content
            else 'the event and tool name only'
        )
        return (
            f'an event hook the document defines: {events}; every hook: the values '
            'it binds; a hook of huginn.yaml: the whole event'
        )

    @override
    def cleaned(self, value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
        return cleaned_hooks(value)


def _disclosure(c: ContainerContract) -> _Disclosure:
    allowed = c.resolve(HuginnConfig).sections.get(DOCUMENT_HOOKS.key)
    return _Disclosure(
        isinstance(allowed, DocumentHooksConfig) and allowed.event_content,
    )


def _source(c: ContainerContract) -> ConfiguredHookSource:
    config = c.resolve(HuginnConfig)
    allowed = config.sections.get(DOCUMENT_HOOKS.key)
    hooks = config.sections.get(HOOKS.key)
    agents = config.sections.get(AGENTS.key)
    return ConfiguredHookSource(
        hooks.root if isinstance(hooks, HookConfigList) else {},
        c.resolve(MCPClientContract),
        c.resolve(HTTPClientContract),
        c.resolve(ClockContract),
        logger=c.resolve(Logger),
        agents=lambda name: (
            agents.root.get(name) if isinstance(agents, AgentConfigList) else None
        ),
        allowed=allowed if isinstance(allowed, DocumentHooksConfig) else None,
        documents=hook_documents(c.resolve(DocumentServiceContract)),
        gate=lambda: c.resolve(ToolGate) if c.bound(ToolGate) else None,
    )


def hook_documents(documents: DocumentServiceContract) -> HookDocuments:
    async def read(scope: TurnScope) -> tuple[JsonValue, ...]:
        # NOTE: the permission gate refuses tools while one of these is unavailable
        return tuple(
            document.value for document in await documents.read('hooks', scope)
        )

    return read


class HooksProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        MCPProvider,
        HTTPClientProvider,
        ClockProvider,
        PermissionProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(
            ConfiguredHookSource,
            factory=_source,
            shared=True,
        )
        container.bind(EventHooks, factory=lambda c: c.resolve(ConfiguredHookSource))
        container.bind(HookDisclosureServiceContract, factory=_disclosure, shared=True)
