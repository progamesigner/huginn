"""Validate already parsed, untrusted MCP documents without I/O or expansion."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal

from httpx2 import URL, InvalidURL
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
)

from .contracts import URLChecker
from .exceptions import MCPPolicyError
from .types import MCPServer


class HostPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)

    ports: tuple[Annotated[int, Field(gt=0, le=65535)], ...] = (443,)
    allow_http: bool = False
    allow_private: bool = False
    allow: tuple[str, ...] = ()
    max_tools: Annotated[int, Field(gt=0, le=1000)] = 32
    max_description: Annotated[int, Field(gt=0)] = 1000
    max_schema_bytes: Annotated[int, Field(gt=0)] = 16384
    max_schema_depth: Annotated[int, Field(gt=0)] = 16
    max_result_bytes: Annotated[int, Field(gt=0)] = 65536
    max_tools_response_bytes: Annotated[int, Field(gt=0)] = 1048576


class MCPCredential(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)

    agents: tuple[str, ...]
    origin: str
    path_prefix: str
    header: str
    value: SecretStr


class DynamicMCPPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)

    hosts: dict[str, HostPolicy] = Field(default_factory=dict)
    credentials: dict[str, MCPCredential] = Field(default_factory=dict)
    max_connections: Annotated[int, Field(gt=0, le=1024)] = 32
    max_scopes: Annotated[int, Field(gt=0)] = 128
    max_servers_per_scope: Annotated[int, Field(gt=0)] = 4
    idle_timeout: Annotated[float, Field(gt=0)] = 300.0
    connect_timeout: Annotated[float, Field(gt=0)] = 3.0
    discovery_timeout: Annotated[float, Field(gt=0)] = 5.0
    call_timeout: Annotated[float, Field(gt=0)] = 30.0
    cooldown: Annotated[float, Field(ge=0)] = 30.0
    close_timeout: Annotated[float, Field(gt=0)] = 5.0
    shutdown_timeout: Annotated[float, Field(gt=0)] = 5.0
    max_document_entries: Annotated[int, Field(gt=0)] = 64

    @property
    def digest(self) -> str:
        data = self.model_dump(mode='json')
        for name, credential in self.credentials.items():
            data['credentials'][name]['value'] = hashlib.sha256(
                credential.value.get_secret_value().encode(),
            ).hexdigest()
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, separators=(',', ':')).encode(),
        ).hexdigest()


class DocumentServer(BaseModel):
    """This model deliberately has no YAML references, bindings or delegation."""

    model_config = ConfigDict(strict=True, extra='forbid', frozen=True)

    url: Annotated[str, Field(min_length=1, max_length=2048)]
    type: Literal['http', 'streamable-http'] = 'http'
    transport: Literal['http', 'streamable-http'] = 'http'
    credential: str | None = None
    allow: Annotated[
        list[Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')]],
        Field(max_length=64),
    ] = Field(default_factory=list)


@dataclass(frozen=True)
class DynamicDefinition:
    name: str
    url: str
    credential: str | None = None
    allow: tuple[str, ...] = ()
    policy_digest: str = ''

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(
                [self.name, self.url, self.credential, self.allow, self.policy_digest],
                separators=(',', ':'),
            ).encode(),
        ).hexdigest()


@dataclass(frozen=True)
class MergeResult:
    servers: tuple[MCPServer, ...]
    dynamic: tuple[DynamicDefinition, ...]
    rejected: Mapping[str, str]


def validate_url(value: str, policy: DynamicMCPPolicy, check_url: URLChecker) -> URL:
    if any(char in value for char in '${}') or 'vars.' in value:
        raise ValueError('environment or variable expansion is not supported')
    try:
        url = URL(value)
    except InvalidURL:
        raise ValueError('invalid server URL') from None
    if url.username or url.password or url.query or url.fragment:
        raise ValueError('URL credentials, query strings and fragments are forbidden')
    if url.host not in policy.hosts:
        raise ValueError('host is not in the operator allowlist')
    rules = policy.hosts[url.host]
    check_url(value, allow_http=rules.allow_http)
    if (url.port or (443 if url.scheme == 'https' else 80)) not in rules.ports:
        raise ValueError('port is not in the operator allowlist')
    return url


def credential_for(
    definition: DynamicDefinition,
    policy: DynamicMCPPolicy,
    agent: str,
    check_url: URLChecker,
) -> MCPCredential | None:
    if definition.credential is None:
        return None
    credential = policy.credentials.get(definition.credential)
    if credential is None:
        raise ValueError('credential is unknown or not authorized for this destination')
    url = validate_url(definition.url, policy, check_url)
    origin = URL(credential.origin)
    if agent not in credential.agents or (url.scheme, url.host, url.port) != (
        origin.scheme,
        origin.host,
        origin.port,
    ):
        raise ValueError('credential is not authorized for this agent or origin')
    check_url(
        definition.url,
        allow_http=policy.hosts[url.host].allow_http,
        path_prefix=credential.path_prefix,
    )
    return credential


def _definition(
    name: str,
    entry: object,
    policy: DynamicMCPPolicy,
    agent: str,
    check_url: URLChecker,
    policy_digest: str,
) -> DynamicDefinition:
    if not re.fullmatch(r'[a-z0-9-]{1,32}', name):
        raise ValueError('server name must match [a-z0-9-]{1,32}')
    if isinstance(entry, dict):
        if (
            'command' in entry
            or entry.get('type') == 'stdio'
            or entry.get('transport') == 'stdio'
        ):
            raise ValueError(
                'stdio and command entries are unsupported; use streamable HTTP',
            )
        if 'headers' in entry:
            raise ValueError('literal headers are forbidden; use a named credential')
    try:
        parsed = DocumentServer.model_validate(entry)
    except ValidationError:
        raise ValueError(
            'invalid document server fields; references and expansion are forbidden',
        ) from None
    url = validate_url(parsed.url, policy, check_url)
    definition = DynamicDefinition(
        name,
        str(url),
        parsed.credential,
        tuple(parsed.allow),
        policy_digest,
    )
    credential_for(definition, policy, agent, check_url)
    return definition


def storable(document: Mapping[str, object]) -> dict[str, dict[str, object]] | None:
    """The document without entries that could hold a literal secret, or None."""
    entries = document.get('mcpServers')
    if not isinstance(entries, dict) or document.keys() - {'mcpServers'}:
        return None
    return {'mcpServers': {k: v for k, v in entries.items() if _by_reference(v)}}


def _by_reference(entry: object) -> bool:
    try:
        url = URL(DocumentServer.model_validate(entry).url)
    except ValidationError, InvalidURL:
        return False
    return not (url.username or url.password or url.query or url.fragment)


def merge(
    yaml: Sequence[MCPServer],
    document: Mapping[str, object],
    *,
    policy: DynamicMCPPolicy,
    agent: str,
    check_url: URLChecker,
) -> MergeResult:
    """Union operator servers with valid document entries; operator names win."""
    if not callable(check_url):
        raise TypeError('dynamic MCP URL checker is required')
    static_names = {server.name.casefold() for server in yaml}
    rejected = dict[str, str]()
    dynamic = []
    entries = document.get('mcpServers')
    if not isinstance(entries, dict) or document.keys() - {'mcpServers'}:
        return MergeResult(
            tuple(yaml),
            (),
            MappingProxyType({'$': 'document must contain only a mcpServers object'}),
        )
    if len(entries) > policy.max_document_entries:
        return MergeResult(
            tuple(yaml),
            (),
            MappingProxyType({'$': 'document entry limit exceeded'}),
        )
    policy_digest = policy.digest
    for name, entry in entries.items():
        if not isinstance(name, str):
            rejected['$'] = 'server names must be strings'
            continue
        if name.casefold() in static_names:
            continue
        try:
            definition = _definition(
                name,
                entry,
                policy,
                agent,
                check_url,
                policy_digest,
            )
            if len(dynamic) >= policy.max_servers_per_scope:
                raise ValueError('dynamic server limit exceeded')
            dynamic.append(definition)
        except (ValueError, TypeError) as error:
            rejected[name] = (
                str(error)
                if isinstance(error, ValueError)
                else 'invalid document server fields'
            )
    return MergeResult(
        (*yaml, *(MCPServer(item.name, item.url) for item in dynamic)),
        tuple(dynamic),
        MappingProxyType(rejected),
    )


def validate_policy(policy: DynamicMCPPolicy, check_url: URLChecker) -> None:
    for host in policy.hosts:
        try:
            valid = URL(f'https://{host}').host == host
        except InvalidURL:
            valid = False
        if not valid or any(char in host for char in '/:@*?#%') or not host:
            raise MCPPolicyError(
                'hosts',
                'hosts must be exact lowercase DNS names or IPv4 addresses',
            )
    for name, credential in policy.credentials.items():
        base = (
            f'credentials.{name}'
            if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name)
            else 'credentials'
        )
        value = credential.value.get_secret_value()
        if (
            value != value.strip()
            or not value.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise MCPPolicyError(base + '.value', 'invalid credential header value')
        try:
            origin = validate_url(credential.origin, policy, check_url)
        except (ValueError, TypeError) as error:
            raise MCPPolicyError(base + '.origin', str(error)) from None
        if origin.path != '/':
            raise MCPPolicyError(
                base + '.origin',
                'credential requires an exact origin without a path',
            )
        if not credential.agents:
            raise MCPPolicyError(
                base + '.agents',
                'credential requires at least one agent',
            )
        if not credential.path_prefix.startswith('/'):
            raise MCPPolicyError(
                base + '.path_prefix',
                'credential path prefix must be absolute',
            )
        try:
            check_url(
                str(origin.copy_with(path=credential.path_prefix)),
                allow_http=policy.hosts[origin.host].allow_http,
            )
        except (ValueError, TypeError) as error:
            raise MCPPolicyError(base + '.path_prefix', str(error)) from None
        if not re.fullmatch(
            r'[A-Za-z0-9!#$%&\'*+.^_`|~-]+',
            credential.header,
        ) or credential.header.lower() in {
            'host',
            'connection',
            'content-length',
            'transfer-encoding',
        }:
            raise MCPPolicyError(base + '.header', 'invalid credential header name')
