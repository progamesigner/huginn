# Configuration

One `huginn.yaml` declares agents, MCP server connections, tool wiring, channel routing, LLM providers, and the API keys that may call the HTTP surface. This page covers the file's mechanics: where it is read from, how secrets stay out of it, how agents share settings, and how to check it. Other pages cover what goes inside:

| Section of the file | Page |
| --- | --- |
| `providers`, `profiles`, `defaults.model`, media tools, `transcription` | [Models and media tools](models.md) |
| `assets`, `skills`, `workflows`, and an agent's `commands`, `subagents` and `brief` | [Skills, commands, subagents, workflows and the brief](assets.md) |
| `permissions`, `hooks`, `document_hooks`, `dynamic_mcp` | [Permissions, hooks and personal settings](permissions.md) |
| `channels` | [Telegram](telegram.md) |
| `runners`, an agent's `use` chain, the `runs` tool | [Runs and runners](runs.md) |
| `triggers`, the `schedules` and `create_callback` tools | [Schedules, triggers and callbacks](automation.md) |
| `tasks`, the `tasks` tool | [Tasks](tasks.md) |
| `api_keys` | [HTTP API](http-api.md#targets-and-access) |

`huginn.example.yaml` at the repository root is a complete config with invented names. It is the only config file this repository holds: real agent names and instructions are treated as secrets, so `huginn.yaml` is gitignored. A unit test loads the example on every CI run, so the schema and the example cannot drift apart.

Every config needs `version` and `agents`. For every option and its default, print the JSON Schema with `huginn config schema`.

## Where settings come from

Huginn reads the config file named by `HUGINN_CONFIG_FILE`, by default `huginn.yaml` in the working directory. Unknown sections and unknown keys are rejected. A key that an earlier version accepted and this one removed fails with a message that names its replacement.

Set `version: 2` in the main file. Huginn also accepts `version: 1`. Included files do not need a version. To convert a v0.13 file, see [Upgrading](upgrading.md#converting-a-v013-config).

There is no live reload. Restart the server to apply a change.

Application settings come from environment variables with the `HUGINN_` prefix, or from a `.env` file in the working directory:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUGINN_CONFIG_FILE` | `huginn.yaml` | Path of the config file. |
| `HUGINN_DATABASE_URL` | unset | SQLAlchemy URL of the PostgreSQL database, for example `postgresql+asyncpg://user:password@host:5432/huginn`. |
| `HUGINN_REDIS_URL` | unset | Redis URL, for example `redis://host:6379/0`. |
| `HUGINN_IDENTITY_LINK_SECRET` | unset | HMAC secret for identity invites. See [Identities](identities.md#prerequisites). |
| `HUGINN_ENVIRONMENT` | `dev` | `dev`, `staging` or `prod`. `dev` logs at DEBUG level, including model request bodies. Set `staging` or `prod` wherever real traffic lands. See [Deployment](deployment.md#logs-and-the-environment-setting). |
| `HUGINN_HTTP_KEEPALIVE_EXPIRY` | `300` | Seconds an idle outbound HTTP connection is kept. |
| `HUGINN_UNTRACED_PATHS` | `["/healthz","/readyz"]` | Request paths that get no request ID in the logs. |

In place of a URL you can give the parts: `HUGINN_DATABASE_HOST`, `_PORT` (5432), `_USER`, `_PASSWORD` and `_NAME`, or `HUGINN_REDIS_HOST`, `_PORT` (6379), `_USER`, `_PASSWORD` and `_DATABASE` (0). A URL wins when both are set.

### Server settings

`bin/server.py` owns the uvicorn runtime layer. It reads four optional environment variables, each with the `HUGINN_SERVER_` prefix. They are read from the real process environment only, not from `.env`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUGINN_SERVER_HOST` | `127.0.0.1` | Address to bind. |
| `HUGINN_SERVER_PORT` | `8000` | Port to listen on. |
| `HUGINN_SERVER_RELOAD` | `false` | Auto-reload on source changes; local development only. |
| `HUGINN_SERVER_TIMEOUT_GRACEFUL_SHUTDOWN` | `60` | Seconds uvicorn waits for open requests when stopping. |

The `HUGINN_SERVER_` prefix is deliberate. Kubernetes injects `HUGINN_PORT=tcp://<ip>:<port>` for a service with the same name, so a bare `HUGINN_PORT` would collide with that value and break int parsing.

These deploy-layer knobs stay separate from `HuginnSettings`, which holds app behavior. `HuginnSettings` lives in `app/core/settings.py` and does read `.env`.

## Secrets

Secrets never sit in the YAML directly. Two indirections keep them out:

- `${ENV_VAR}` string interpolation, for values that vary per environment (a hostname, say).
- `value_from: {env: NAME}` or `value_from: {file: /path}`, which replace the whole node with an environment variable or a file's contents. Use this for anything that must not be readable in the dumped config, like `mcp_servers.<name>.auth`.

Huginn resolves both before Pydantic validation runs. A missing variable or file therefore fails loading with the offending field path (e.g. `mcp_servers.memory.auth`) instead of a stack trace.

## Validating a config file

The `huginn` command is the project's CLI. Run it as `uv run huginn ...` in a checkout; inside the container image it is on `PATH`, so `huginn ...` works directly.

`huginn config validate [path]` loads a config file through the same path production uses.

- On success it prints a summary: providers, agent names, tools, MCP servers, and channel routing. It never prints instructions content.
- On failure it exits 1 with a field-pathed error.
- When no path is given, it defaults to `HUGINN_CONFIG_FILE`.
- Every `${VAR}` the file names must be set, because validation resolves them.

`huginn config schema` prints the config's JSON Schema for editor completion (e.g. `yaml-language-server`).

## Splitting the file

A config file can list other files under `includes`, as paths or globs relative to the including file. Huginn merges their sections. Two files may add different entries to the same section, such as two agents, but defining the same entry or the same scalar section twice is an error. `huginn config upgrade` does not follow includes.

## Presets

An agent can take shared settings from one or more `presets` with `extends`, which accepts a preset name or a list of names. Presets can extend other presets. The agent's own values win, and how each key combines depends on the key:

- `mcp`, `use`, `tools`, and `assets` replace the entire inherited field. For example, `mcp: {}` removes all MCP references inherited from a preset.
- `vars` merge by key.
- `hooks` lists are joined, without duplicates.
- Other mappings merge key by key, and any other value is replaced.

## Agent variables

Presets and agents accept `vars` with scalar JSON values, including `${ENV}` strings. Variables merge by key through `extends`; the agent's own values win. Reference them with `vars.<name>` in a server default, MCP reference, hook, asset source, or tool binding. An undefined variable stops config loading and names the agent and reference.

```yaml
version: 2
presets:
  research:
    vars: {agent: research}
mcp_servers:
  memory:
    transport: http
    url: https://memory.example/mcp
    bind: {agent: vars.agent, user: memory_scope}
hooks:
  context:
    kind: mcp
    server: memory
    tool: load_session_context
    bind: {agent: vars.agent, user: memory_scope}
agents:
  scout:
    extends: research
    description: Research assistant
    instructions: Help with research.
    mcp: {memory: {}}
    hooks: [context]
```

Bindings use the originating agent's variables for turns, subagents, and worker tools. Hook and asset caches include the resolved values.

## Tools

Agents can list built-in tools such as `read_document`, `write_document` and `fetch` directly under their `tools`, without top-level declarations. Any registered kind whose settings all have defaults can be used this way; `params`, `inject` and `bind` are validated as usual. Tools that require settings, such as `websearch`, need a top-level `tools` entry. A declaration with the same name overrides the implicit tool. The summary from `huginn config validate` marks automatically configured tools as `implicit`.

Agent tool lists can mix names and objects, for example: `tools: [read_document, fetch, {name: websearch, params: {max_results: 5}}]`.

## MCP servers

MCP references are keyed by server name. Use `mcp: {memory: [recall_memory_notes]}` for an allowlist, or `mcp: {memory: {allow: [recall_memory_notes], inject: {agent: advisor}}}` for per-agent settings. The object also accepts `delegate` and `bind`.

Server declarations under `mcp_servers` accept default `allow` and `delegate` lists. An agent must still list the server, for example `mcp: {memory: {}}`, to inherit its tools. An explicit `allow` or `delegate` replaces that entire default list; use `{allow: [], delegate: []}` to clear both. The list shorthand replaces `allow` and inherits `delegate`. Delegated tools must be in the effective allowlist.

Server `inject` and `bind` defaults apply to agent references and MCP asset sources; local values override individual keys. A key shared by the effective `inject` and `bind` is rejected. Local turns and worker MCP lending use the same effective permissions and bindings.

Servers from other hosts can also be added while Huginn runs, if `dynamic_mcp` allows the host. No host is allowed by default. See [Runtime MCP servers](permissions.md#runtime-mcp-servers).
