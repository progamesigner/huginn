from typing import Annotated, Literal

from pydantic import Field, HttpUrl, RootModel, SecretStr

from app.core.config.exceptions import InvalidConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.features.agents.config import AGENTS, InjectionConfig
from lib.egress.urls import checked_url
from lib.mcp.dynamic import DynamicMCPPolicy, validate_policy
from lib.mcp.exceptions import MCPPolicyError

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
        for server, methods in agent.group.mcp.items():
            shared = servers.get(server)
            if (
                shared is None
                or shared.auth is not None
                or shared.bind
                or shared.inject
                or shared.url.username
                or shared.url.password
                or shared.url.query
                or set(methods).intersection(shared.delegate)
                or (shared.allow and not set(methods).issubset(shared.allow))
            ):
                raise InvalidConfigError(
                    f'agents.{agent_name}.group.mcp requires allowed methods on an unbound public server',
                )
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


def _validate_dynamic_mcp(config: HuginnConfig) -> None:
    try:
        validate_policy(config.section(DYNAMIC_MCP), checked_url)
    except MCPPolicyError as error:
        raise InvalidConfigError(str(error)) from None
    except ValueError, TypeError:
        raise InvalidConfigError('dynamic_mcp: invalid operator policy') from None


DYNAMIC_MCP = SectionSpec(
    'dynamic_mcp',
    DynamicMCPPolicy,
    validate=_validate_dynamic_mcp,
)
