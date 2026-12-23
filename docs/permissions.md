# MCP servers added at runtime

Servers under `mcp_servers` are fixed when Huginn starts. This page covers those that are added later, and the limits `huginn.yaml` puts on them.

## Runtime MCP servers

`MCPManager.replace_scope(agent, scope, document)` replaces one scope's dynamic definitions
from an already parsed `{"mcpServers": {"name": {"url": "https://host/mcp", "allow": ["search"]}}}` document.
Use `manager.for_scope(agent, scope)` for discovery and calls; its `servers` property lists
static and scope-local names. The caller must derive the scope from authenticated
agent context, including the user or tenant where applicable, and must not accept a
model-supplied scope. Document loading from Muninn or a directory is a separate integration;
this API does not read files or add tools to agent turns automatically. `MCPProvider`
supplies the guarded dynamic connector. A standalone `MCPManager` must be given a
trusted `dynamic_connector` and `dynamic_url_check=lib.egress.urls.checked_url`.
A missing URL checker is an error; a missing connector makes dynamic calls fail closed.
The app validates operator policy at config load, and standalone managers validate it
when constructed. Static servers
continue to use the existing connector.

`lib.mcp.dynamic.merge(yaml_servers, document, policy=policy, agent=agent, check_url=checked_url)` is a pure validation
and union function. It returns `servers`, `dynamic` definitions and per-entry
`rejected` reasons. `mcp_servers` names win every clash, ignoring case. Dynamic names
must match `[a-z0-9-]{1,32}`. Bad entries are omitted individually. Only streamable HTTP is accepted (`type` or `transport` may be `http`
or `streamable-http`); command/stdio entries, literal headers, environment expansion,
URL credentials, query strings and fragments are rejected. An optional `credential`
is a name defined by the operator, never a secret from the document. Documents with
more than `max_document_entries` (default 64) are rejected before entry validation;
valid-sized documents calculate the operator policy digest once.

The `dynamic_mcp` section defaults to an empty host allowlist. Opt in with exact
lowercase hostnames and explicit tool patterns:

```yaml
dynamic_mcp:
  hosts:
    tools.example.com:
      ports: [443]
      allow: [search_*, read_item]
      max_tools: 32
      allow_http: false
      allow_private: false
  credentials:
    tools_reader:
      agents: [scout]
      origin: https://tools.example.com
      path_prefix: /tenant-a
      header: Authorization
      value:
        value_from: {env: TOOLS_READER_AUTHORIZATION}
  max_connections: 32
  max_scopes: 128
  max_servers_per_scope: 4
  idle_timeout: 300
  connect_timeout: 3
  discovery_timeout: 5
  call_timeout: 30
  cooldown: 30
  close_timeout: 5
  shutdown_timeout: 5
  max_document_entries: 64
```

Each credential is tied to an agent allowlist, exact origin (including port), path
prefix and header name. Paths containing traversal, encoded slashes or semicolon
parameters are rejected. Header values must be ASCII without surrounding whitespace
or control characters; config errors hide input values.
The document lists exact tool names in `allow`; tools must also match the YAML host's
`allow` patterns. Both default to `[]`, denying all tools. Discovery examines at most
`max_tools` advertised entries. Invalid names, oversized descriptions and schemas are
omitted individually. Host settings also bound `max_description` (1,000 characters),
`max_schema_bytes` (16 KiB), `max_schema_depth` (16) and `max_result_bytes` (64 KiB).
`max_result_bytes` also limits raw HTTP response bytes before parsing or decompression.
`tools/list` has a separate `max_tools_response_bytes` limit (default 1 MiB). The
transport requests `Accept-Encoding: identity`, rejects compressed responses and
closes a stream as soon as the next chunk exceeds its budget. These limits apply
per HTTP response, including long-lived SSE streams. HTTP hooks can use the same
`PinnedHTTPTransport(max_response_bytes=...)` guard. Oversized results fail the call.
Duplicate tool names are all omitted, and descriptions are marked as third-party content.
Malformed replies and connection failures expose a fixed message and start a
cooldown. A valid JSON-RPC error or `isError: true` fails only that call as
`MCPToolError`, preserving a bounded ASCII code and a fixed message. External
cancellation also leaves the connection usable; only the runtime's own expired
deadlines trigger timeout retirement. The total discovery deadline does not retire
servers still queued behind it. JSON and SSE envelopes are validated before SDK
parsing so a malformed reply cannot be confused with a valid peer RPC error.
Dynamic SDK logs omit payloads, including late-created `mcp` and `httpcore2`
loggers; static logs keep their behavior. Operator errors name the field path
without printing the rejected value.
Dynamic `MCPToolInfo` values expose `identity` as `(server, tool)`, plus `agent`,
`scope`, `server_url`, `definition_digest` and `schema_digest`. The definition digest also binds the
operator policy and credential configuration. Approval code can call
`ScopedMCPClient.call_verified(info, arguments)` to recheck these bindings and the
current schema before invoking the tool. Integration must use `call_verified` for
approved calls; the existing `MCPTool.invoke` path does not perform this digest check.
The full `mcp__{server}__{tool}` name can reach 103 characters (5 + 32 + 2 + 64).
Before exposing it, enforce each LLM provider's name length limit. Double underscores
still make a dynamic `memory` / `x__read` ambiguous with a YAML `memory__x` / `read`;
keep `(server, tool)` as identity and resolve display-name collisions at integration.

HTTPS is required unless that host has `allow_http: true`. Loopback, link-local,
private and cluster addresses are blocked unless that exact host has
`allow_private: true`. Every HTTP request resolves and checks all DNS answers,
then connects to a checked numeric IP while retaining the original hostname for
TLS verification. Connection failures try the remaining checked addresses within
the original connect timeout; failures after sending a request are never replayed.
Redirects are rejected, and dynamic clients ignore proxy environment variables.
Dynamic GET requests receive a local 405 and never reach the remote server.
Server push and stream resumption are not supported for dynamic connections;
an interrupted SSE response fails that call. Static MCP transports keep their existing behavior.

Dynamic sessions connect lazily and are keyed by agent, scope and definition digest.
`discover_dynamic()` discovers servers concurrently, with a per-server timeout and
a total discovery deadline; failures are omitted and retried after a cooldown.
Replacement or removal retires the old session after its active calls finish;
a later call uses the new definition. The global connection limit includes retired
sessions with active calls and all closing sessions. Each scope has the same
`max_servers_per_scope` limit on connections, including retired and closing ones.
At capacity, the least recently used idle session that is not already closing is
closed. The caller waits on existing cleanup only when every idle session is
already closing; if every session is busy, the new call fails. Idle sessions are also closed
automatically after `idle_timeout` seconds. Scope and per-scope definition limits
bound the registry. When the scope registry is full, the least recently used scope
without an active call is evicted; a loader can register it again on a later turn.
The registry lock guards state only. Closing runs in managed tasks outside the lock,
with `close_timeout` as its deadline; closing sessions keep their connection slots.
Lease release decrements users before any await, so repeated cancellation cannot
strand a caller. `dispose()` drains calls and cleanup within `shutdown_timeout`,
then cancels remaining calls and connections. Dynamic failures never enter static startup, heartbeat or health checks.
