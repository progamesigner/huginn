from collections.abc import Mapping
from typing import cast, override

from pydantic import JsonValue

from app.core.config.registry import HuginnConfig
from app.core.providers.database import DatabaseProvider
from app.core.providers.guid import GUIDProvider
from app.core.providers.logging import LoggingProvider
from app.core.providers.temporal import ClockProvider
from app.features.agents.contracts import ToolGate
from app.features.agents.providers import AgentProvider
from app.features.assets.contracts import AssetsServiceContract
from app.features.assets.providers import AssetsProvider
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.providers import IdentityProvider
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.interactions.providers import InteractionProvider
from app.features.mcp.config import MCP_SERVERS
from app.features.mcp.providers import MCPProvider
from lib.container import ContainerContract, ProviderContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.mcp.dynamic import storable
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import DocumentServiceContract, HookDisclosureServiceContract
from .documents import DocumentService, cleaned_permissions, policy_documents
from .repositories import DocumentRepository
from .services import PermissionGate, ServerInfo, policy
from .sources.sqlalchemy import ConfigDocumentRecord

__all__ = ('ConfigDocumentRecord', 'PermissionProvider')


def server_info(config: HuginnConfig, name: str) -> ServerInfo:
    server = config.section(MCP_SERVERS).root.get(name)
    if server is None:
        return ServerInfo()
    return ServerInfo(str(server.url), server.model_dump_json())


def _gate(c: ContainerContract) -> PermissionGate:
    return PermissionGate(
        lambda: policy(c.resolve(HuginnConfig)),
        lambda: (
            c.resolve(InteractionServiceContract)
            if c.bound(InteractionServiceContract)
            else None
        ),
        lambda: (
            c.resolve(ApprovalServiceContract)
            if c.bound(ApprovalServiceContract)
            else None
        ),
        lambda name: server_info(c.resolve(HuginnConfig), name),
        logger=c.resolve(Logger),
        documents=policy_documents(c.resolve(DocumentServiceContract)),
        disclosure=lambda: (
            c.resolve(HookDisclosureServiceContract).receives()
            if c.bound(HookDisclosureServiceContract)
            else None
        ),
    )


def cleaned_mcp(value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    return cast('dict[str, JsonValue] | None', storable(value))


def _documents(c: ContainerContract) -> DocumentService:
    def cleaned_hooks(value: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
        # NOTE: without the feature nothing can check a hook, so none is valid
        if not c.bound(HookDisclosureServiceContract):
            return None
        return c.resolve(HookDisclosureServiceContract).cleaned(value)

    return DocumentService(
        lambda: c.resolve(HuginnConfig),
        lambda: c.resolve(AssetsServiceContract),
        DocumentRepository(
            lambda: c.resolve(DatabaseContract),
            c.resolve(GUIDContract),
            c.resolve(ClockContract),
        ),
        lambda: c.resolve(IdentityResolutionServiceContract),
        {
            'permissions': cleaned_permissions,
            'hooks': cleaned_hooks,
            'mcp': cleaned_mcp,
        },
        logger=c.resolve(Logger),
    )


class PermissionProvider(ProviderContract):
    dependencies = (
        AgentProvider,
        AssetsProvider,
        ClockProvider,
        DatabaseProvider,
        GUIDProvider,
        IdentityProvider,
        InteractionProvider,
        LoggingProvider,
        MCPProvider,
    )

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(DocumentServiceContract, factory=_documents, shared=True)
        container.bind(PermissionGate, factory=_gate, shared=True)
        container.bind(ToolGate, factory=lambda c: c.resolve(PermissionGate))
