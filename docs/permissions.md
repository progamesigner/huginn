# Permissions, hooks and personal settings

This page covers what limits an agent's tools: rules in `huginn.yaml` that allow, ask or deny, hooks that run around a tool call, and the documents with which people narrow their own agent or add MCP servers to it. `huginn.yaml` sets the limits, and nothing a person or an agent writes can widen them.

## Tool permissions

`permissions` in `huginn.yaml` decides whether a tool is allowed, needs a person's approval, or is denied:

```yaml
permissions:
  rules:
    - tool: mcp__mail__send
      action: ask
    - tool: mcp__mail__*
      action: deny
    - tool: fetch
      action: ask
  safe: [websearch]
```

- `tool` is a built-in tool name, `mcp__server__tool`, or `mcp__server` for every tool of a server. `*` is the only wildcard. A bare name never matches an MCP tool.
- The first matching rule wins. A tool no rule matches is allowed, so a file without `permissions` changes nothing. No tool asks by default. Set `ask` on `fetch` or `browser` yourself if you want it.
- The same check covers chat turns, subagents, and the tools Huginn lends to runners. A denied tool is not offered to the model.
- Permissions and hooks do not govern a runner's own native tools, such as its shell and file edits, or its own MCP servers, or what a provider does inside a tool. Restrict those on the runner.
- A person's own [permission document](#personal-configuration-documents) can only make a tool stricter. `safe` names the tools that still run while such a document cannot be read and no earlier copy exists.

With `ask`, the call does not run. Huginn sends a card with the agent, the server host, the full tool name and the arguments; those `huginn.yaml` sets are listed by name without their values. Then the turn ends. After the person presses Approve, the agent may make that exact call once within an hour. A change to the arguments, the server's configuration or the tool's schema needs a new approval. Identical calls made at the same moment can each send a card, and every card you approve runs the call once. While a card of a turn waits, its later calls to allowed tools are refused too, so it can only answer. Huginn saves the approval and its turn together. Another worker can take over after a crash. If the turn fails or is cancelled, it gives up the unused approval. If a person cancels only a run that a runner does in the background, a card this run opened stays valid until it expires, and still runs the call only when the person presses Approve. The call is refused when the turn has no single linked account, as in most schedules and triggers, or when the arguments do not fit on the card.

## Hooks on tool calls and replies

A hook has an `event`: `turn` (the default, loads text before a turn), `before_tool`, `after_tool` or `after_reply`. Attach it to an agent through `hooks`, as before.

```yaml
hooks:
  guard:
    kind: http
    url: https://policy.example/check
    method: POST
    event: before_tool
    tools: [mcp__mail__*]
    on_error: block # or continue
    document_callable: true

document_hooks:
  http_hosts: [hooks.example]
  mcp_tools:
    memory: [load_session_context]
  bindable: [channel, chat]
```

- `tools` uses the same patterns as `permissions`. A `before_tool` hook blocks the call by answering `{"decision": "block", "reason": "..."}`. An empty reply or `{"decision": "allow"}` allows it. When the hook fails or times out, or its reply is anything else or 64 KiB or longer, `on_error` decides; earlier versions treated such replies as allow.
- The after events run in the background and never fail a turn.
- An MCP hook gets the event as the `hook_event` argument, an HTTP hook gets it as a JSON body when `method` is `POST`, and a shell hook reads it from stdin. An HTTP `GET` hook gets only its bound values.
- A hook's own calls go straight to its server, so they trigger no hook.
- A hook written in `huginn.yaml` is the operator's own guard and is not subject to `permissions`, so denying its tool there or in a document cannot switch it off.
- `after_reply` covers chat turns that Huginn answers itself, not turns a runner answers.

Hooks in `huginn.yaml` are the operator's own guard, so permission rules do not apply to them. A person's own [hooks document](#personal-configuration-documents) can add to these, and `huginn.yaml` wins on a name clash. A document may name a `document_callable` hook as `{ref: guard}`, or define an `mcp` or `http` hook of its own:

- An MCP hook may call only a tool listed in `mcp_tools` that the agent's own `mcp` reference allows, and that no permission rule denies or sets to `ask`. The reference's `inject` and `bind` still apply.
- An HTTP hook sends a `GET` with no headers to a listed HTTPS host, over a connection pinned to a public address.
- A document's hook learns only the event and the tool name. `event_content: true` under `document_hooks` also sends it the arguments, results and replies.
- While a hooks document cannot be read, or an entry of it that may block cannot be loaded, `before_tool` calls are blocked.
- A document binds only the values in `bindable`, never `vars.*` or `binding.*`. Nothing is expanded from the environment.
- Its output enters the turn as external content, not as instructions. It gets at most 5 seconds, is cached for at most 5 minutes, and is cut to 4000 characters per hook and 8000 per turn.

## Personal configuration documents

Each person can keep three documents in their own library: `permissions`, `hooks` and `mcp`. Set their paths on an [asset source](assets.md#configuration-documents). An agent reads them from the source named `default`, or from the one in `agents.<name>.documents.source`.

- `permissions` holds `rules` as in [Tool permissions](#tool-permissions), and can only make a tool stricter than `huginn.yaml` does.
- `hooks` holds hooks within the limits of `document_hooks`.
- `mcp` holds `mcpServers`. Only hosts and tools that `dynamic_mcp` allows are added. Their tools pass the same permissions, hooks and path checks as every other tool.

When several people share a turn, everyone's permissions and hooks apply, and nobody's servers are added.

A person who edits a document in the library changes it at once, without an approval; Huginn notices within 5 seconds. The agent can edit them only through the `config_documents` tool. Memory tools cannot write, move or delete these files or the folders above them. A change that only makes limits stricter applies at once. Any other change, including every added or changed hook or server, shows the person a card and waits for their button. Subagents, runners and unattended turns cannot make one.

Huginn stores the last valid copy of each document in PostgreSQL:

- **A document disappears, breaks or cannot be read:** the stored copy keeps applying, also after a restart, and the agent tells the person. They can restore or fix the file, or ask the agent to remove the document and approve that with the button.
- **There is no stored copy, or it is damaged:** tools are refused, except those in `safe` and `config_documents`. For an `mcp` document only its servers are missing.
- **A document that only allowed things disappears:** it counts as removed.
- **The library is no longer known to be only this person's:** the stored copy is not used, and tools are refused until the library is theirs alone again.

Documents name a credential and never contain one. One with literal headers, a query string or a password in a URL is refused or loses that entry, but Huginn cannot recognize a secret written into a hook's `arguments`. Do not list the memory library's host under a second name in `dynamic_mcp.hosts`: path checks compare host names.

## Runtime MCP servers

`MCPManager.replace_scope(agent, scope, document)` replaces one scope's dynamic definitions
from an already parsed `{"mcpServers": {"name": {"url": "https://host/mcp", "allow": ["search"]}}}` document.
Use `manager.for_scope(agent, scope)` for discovery and calls; its `servers` property lists
static and scope-local names. The caller must derive the scope from authenticated
agent context, including the user or tenant where applicable, and must not accept a
model-supplied scope. In chat turns and for runners Huginn does this from each person's
`mcp` document; see [Personal configuration documents](#personal-configuration-documents). `MCPProvider`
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
current schema before invoking the tool. Tools from an `mcp` document always use it.
A name longer than 64 characters is offered shortened, with a hash at its end; permission
rules and approval cards still use the full `mcp__server__tool` name. A tool whose name
repeats another, or could be read as a tool of a `mcp_servers` entry, is left out.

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
