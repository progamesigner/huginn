from typing import override

from app.core.config.registry import HuginnConfig
from app.core.providers.logging import LoggingProvider
from app.features.agents.contracts import ToolGate
from app.features.agents.providers import AgentProvider
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.interactions.providers import InteractionProvider
from app.features.mcp.config import MCP_SERVERS
from app.features.mcp.providers import MCPProvider
from lib.container import ContainerContract, ProviderContract
from lib.observability import Logger

from .contracts import HookDisclosureServiceContract
from .services import PermissionGate, ServerInfo, policy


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
        disclosure=lambda: (
            c.resolve(HookDisclosureServiceContract).receives()
            if c.bound(HookDisclosureServiceContract)
            else None
        ),
    )


class PermissionProvider(ProviderContract):
    dependencies = (LoggingProvider, AgentProvider, InteractionProvider, MCPProvider)

    @override
    def __call__(self, container: ContainerContract) -> None:
        container.bind(ToolGate, factory=_gate, shared=True)
