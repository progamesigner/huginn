from typing import Annotated, Literal

from pydantic import Field, HttpUrl, RootModel, SecretStr

from app.core.config.registry import HuginnConfig, SectionSpec
from app.features.agents.config import AGENTS, InjectionConfig

from .exceptions import UnknownMCPServerReferenceError

type Transport = Literal['http']


class MCPServerConfig(InjectionConfig):
    transport: Annotated[Transport, Field()]
    url: Annotated[HttpUrl, Field()]
    auth: Annotated[SecretStr | None, Field()] = None
    allow: Annotated[tuple[str, ...], Field()] = ()
    delegate: Annotated[tuple[str, ...], Field()] = ()


class MCPServerConfigList(RootModel[dict[str, MCPServerConfig]]):
    pass


def _describe_mcp_servers(config: HuginnConfig) -> list[str]:
    servers = config.section(MCP_SERVERS).root
    return [f'mcp_servers: {", ".join(sorted(servers)) or "none"}']


def _validate_agent_mcp_refs(config: HuginnConfig) -> None:
    servers = config.section(MCP_SERVERS).root

    for agent_name, agent in config.section(AGENTS).root.items():
        for server, ref in agent.mcp.items():
            if server not in servers:
                available = ', '.join(sorted(servers)) or 'none'
                raise UnknownMCPServerReferenceError(
                    f'agents.{agent_name}.mcp.{server}:'
                    f' unknown mcp server {server!r}; available: {available}',
                )
            agent.mcp[server] = ref.with_defaults(
                servers[server],
                f'agents.{agent_name}.mcp.{server}',
            )


MCP_SERVERS = SectionSpec(
    'mcp_servers',
    MCPServerConfigList,
    describe=_describe_mcp_servers,
    validate=_validate_agent_mcp_refs,
)
