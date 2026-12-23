# Huginn

[![CI](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml/badge.svg)](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml)

Huginn is a self-hosted agent harness. It runs as a long-lived FastAPI service that owns the agent loop, the tool registry, MCP client connections, and response streaming.

Plain LLM chat is stateless: you send a message, you get one back, and nothing carries over. Huginn turns that into a persistent agent service with state, tools, and memory. Conversations are stored in PostgreSQL, messages come in over multiple channels (Telegram first), and each request is routed to the right agent. New tools and skills plug in without changes to the core.

Configuration and secrets, including agent names and instructions, never live in this repository. That boundary keeps the code itself safe to publish.

## Contents

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Conversation history and delivery](#conversation-history-and-delivery)
- [Configuration](#configuration)
  - [Secrets](#secrets)
  - [Choosing the LLM](#choosing-the-llm)
  - [Validating a config file](#validating-a-config-file)
  - [How the config reaches production](#how-the-config-reaches-production)
  - [Scoped agent assets](#scoped-agent-assets)
  - [Personal commands and Telegram menus](#personal-commands-and-telegram-menus)
  - [Constrained subagents](#constrained-subagents)
  - [Collaboration brief](#collaboration-brief)
- [Language and time zones](#language-and-time-zones)
- [HTTP API](#http-api)
- [Runs for runners](#runs-for-runners)
- [Deployment](#deployment)
  - [Releasing](#releasing)
- [Upgrading from v0.13](#upgrading-from-v013)
- [Identity administration](#identity-administration)
- [Development](#development)
- [Architecture](#architecture)
- [License](#license)

## Requirements

- Python 3.15
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL, for conversations, file storage and identities. Point `HUGINN_DATABASE_URL` at it and apply the migrations (see [Migrations](#migrations)) before starting the server.
- Redis, for chat locks, live run streams and Telegram update deduplication. Point `HUGINN_REDIS_URL` at it.

Both URLs are optional settings, but `/readyz` checks both, so the service reports ready only when PostgreSQL and Redis are reachable. The test suite does not need either one: it starts throwaway containers when Docker is available (see [Database integration tests](#database-integration-tests)).

## Quick start

Install the dependencies and run commands inside the project environment:

```sh
uv sync                 # create .venv and install everything from uv.lock
uv run <cmd>            # run a command inside the project environment
```

The HTTP service is built by the `bin.server:create` factory. Start it locally with:

```sh
uv run server
```

### Server settings

`bin/server.py` owns the uvicorn runtime layer. It reads three optional environment variables, each with the `HUGINN_SERVER_` prefix. They are read from the real process environment only, not from `.env`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUGINN_SERVER_HOST` | `127.0.0.1` | Address to bind. |
| `HUGINN_SERVER_PORT` | `8000` | Port to listen on. |
| `HUGINN_SERVER_RELOAD` | `false` | Auto-reload on source changes; local development only. |

The `HUGINN_SERVER_` prefix is deliberate. Kubernetes injects `HUGINN_PORT=tcp://<ip>:<port>` for a service with the same name, so a bare `HUGINN_PORT` would collide with that value and break int parsing.

These deploy-layer knobs stay separate from `HuginnSettings`, which holds app behavior. `HuginnSettings` lives in `app/core/settings.py` and does read `.env`.

### Health checks

`/healthz` answers 200 as long as the process is alive. `/readyz` answers 200 when the service is ready to take traffic.

```sh
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz
```

## Conversation history and delivery

PostgreSQL stores an append-only event log for each conversation. A chat identifies a channel and external chat ID; a conversation is one segment of that chat's history. `/new` closes the current segment and opens another. Closing a segment preserves its events, and work already bound to it can still finish there.

Messages, service pushes, cards, answers, steers, run results and system notices share the log. A per-conversation `seq` determines their committed order. Pushes replay where they occurred, including pushes received while a turn was running. Event UUIDs and timestamps do not determine replay order. Revisions and retractions append events instead of rewriting earlier bodies.

The model's history is rendered from these events with UTC timestamps and authors. The current input also carries the current UTC time, the user's local time and weekday, and elapsed time since the previous event. Service and webhook text is marked as external content. System notices use stable English code/parameter text in model history. Stored tool-call and tool-result events are excluded from replay. Compaction runs before a model call when needed and records the sequence range covered by its summary.

An event and its complete outbound delivery plan commit in one transaction. A channel outbox worker then delivers the plan, retries temporary failures and records permanent refusals. External sends cannot roll back a committed event. Telegram shows typing status and sends completed segments; it no longer streams character-by-character drafts. A network failure after Telegram accepted a send can cause a duplicate on retry.

Runner sessions track the last input sequence consumed by each agent and executor. A resumed session catches up on later events without replaying its own recorded output. Only successful reports replace the saved session. Failed or cancelled runs keep the last successful session and catch up from there on the next turn.

## Configuration

The v0.14 configuration uses qualified model references, ordered execution chains and shared profiles. The YAML `version` marker remains optional and accepts only `1` or `2`; `version: 3` is not accepted. Use [config upgrade](#validating-a-config-file) to convert a v0.13 file.

One `huginn.yaml` declares agents, MCP server connections, tool wiring, channel routing, LLM providers, and the API keys that may call the HTTP surface. Huginn validates it against the `HuginnConfig` Pydantic schema in `app/core/config/schema.py`.

`huginn.example.yaml` at the repository root is a fake-named, fully runnable copy of that schema. It is the only config file this repo ever holds. Real agent names and instructions are treated as secrets, so `huginn.yaml` itself is gitignored. CI validates `huginn.example.yaml` on every push so the schema and the example can never drift apart.

### Secrets

Secrets never sit in the YAML directly. Two indirections keep them out:

- `${ENV_VAR}` string interpolation, for values that vary per environment (a hostname, say).
- `value_from: {env: NAME}` or `value_from: {file: /path}`, which replace the whole node with an environment variable or a file's contents. Use this for anything that must not be readable in the dumped config, like `mcp_servers.<name>.auth`.

Huginn resolves both before Pydantic validation runs. A missing variable or file therefore fails loading with the offending field path (e.g. `mcp_servers.memory.auth`) instead of a stack trace.

### Choosing the LLM

Native Gemini uses `adapter: gemini` and the Google GenAI SDK. Install `huginn[gemini]`
when running outside the supplied Docker image. It supports streamed text, images and
PDF inputs, function calls, structured output and thinking. Signed response parts are
kept unchanged while the agent executes tools and returned on its next model call.
Gemini uses implicit context caching; Huginn does not create explicit cache resources
or translate `cache_control` markers into Google cache entries.

Decision providers can also use `adapter: gemini` to call the Gemini Decisions API
with choice questions and text state. This adapter uses REST and needs no SDK.
Set `model: google/MODEL` on an `images` or `speech` tool, where `google` names
a provider with `adapter: gemini`, to use native media generation through
`generateContent`. The tools inherit the provider's endpoint and use Google's API host
when it has no `base_url`. The image sizes select aspect ratios (1:1, 3:2 or 2:3),
not exact pixel dimensions. Gemini ignores image `quality` with a configuration warning.
Speech accepts a Google voice name, supports `format: opus`, and converts mono 16-bit
PCM or WAV to ogg/opus using ffmpeg. Gemini speech configuration fails at startup if
ffmpeg or its libopus encoder is missing. The Docker image copies a pinned
[static ffmpeg build](https://github.com/wader/static-ffmpeg) with libopus; its
documentation and component versions live under `/usr/local/share/doc/ffmpeg`.
Local installs need an ffmpeg build with libopus. See the commented examples in
`huginn.example.yaml`; existing OpenAI tool settings keep their defaults.

OpenAI speech uses the audio speech endpoint by default. OpenAI shuts down `gpt-4o-mini-tts`,
`tts-1` and `tts-1-hd` on 2027-01-06, and their replacement `gpt-realtime-2.1-mini` works
only over the Realtime API. Set `transport: realtime` on the `speech` tool to use it:

```yaml
narrator:
  kind: speech
  model: openai/gpt-realtime-2.1-mini
  transport: realtime
  voice: alloy
```

Huginn then opens a WebSocket to the Realtime endpoint under the same base URL, so a gateway
such as Bifrost must allow WebSocket upgrades. This transport supports only `format: opus` and
needs ffmpeg with libopus, which Huginn checks at startup. The voices are `alloy`, `ash`,
`ballad`, `coral`, `echo`, `sage`, `shimmer`, `verse`, `marin` and `cedar`.

A Realtime model can change the words it reads, so Huginn compares the returned transcript
with the text. Punctuation, case and number formatting do not count as differences, in
Traditional Chinese or English. A decimal point, minus sign, percent sign or boundary between
two numbers does count. A reading passes when its numbers match, at most 10% of its words or
Chinese characters differ, and no more than four in a row differ. Huginn logs the number of
differences without the text. If a reading fails, Huginn tries once more on a new connection,
and a second failure is a tool error, so the agent can answer in writing. The agent's
`tool_timeout` (60 seconds by default) covers both attempts.

Every chat or decision model reference uses `provider/model`: the prefix names a configured
provider, and the remainder names the model. Huginn splits at the first slash,
so `bifrost/openai/gpt-5.6-sol` selects provider `bifrost` and model `openai/gpt-5.6-sol`.
This applies to defaults, agents, API runtimes and fallbacks, subagent definitions, routers,
and router shadows. Decision routers and shadows require a decision provider; chat models
require an LLM provider. Bare model names and separate `provider` fields are rejected.
An omitted chat model inherits the complete `defaults.model` reference.

For LLM providers, `models` is optional. Omit it to accept any model name; include a list
or mapping to restrict the provider to those names. An empty list or mapping allows no models.
Capabilities follow the model name, after removing a leading gateway vendor segment:
Claude models support vision, PDF documents and explicit cache breakpoints; GPT-4o,
GPT-4.1, GPT-5, o3, o4 and Gemini models support vision and PDF documents. Unknown model
names have no capabilities unless overridden. Startup summaries list declared or referenced unknown chat models
that have no overrides.

A `models` mapping overrides individual capabilities, while omitted fields keep catalog defaults:

```yaml
models:
  anthropic/claude-sonnet-5: {cache: false}
  custom-model: {vision: true, documents: true}
```

The provider-level `vision`, `documents` and `cache_control` lists are removed.
Image and speech tools and top-level `transcription` also accept `model: provider/model`.
They inherit the LLM provider's API key, adapter (`openai` or `gemini`) and base URL;
the provider's `models` allow-list applies only to chat models. Media clients add their
own API version path, so an inherited trailing `/v1` (OpenAI) or `/v1beta` (Gemini)
is removed before that path is added. A provider without `base_url` uses the vendor default.
Do not combine this form with `api_key`, `base_url`, or `vendor` (`kind` for transcription).
The explicit form with a bare model name and its own API key still works, including
ElevenLabs transcription with `kind: elevenlabs`.

Agents can list built-in tools such as `read_document`, `write_document` and `fetch`
directly under their `tools`, without top-level declarations. Any registered kind whose
settings all have defaults can be used this way; `params`, `inject` and `bind` are
validated as usual. Tools that require settings, such as `websearch`, need a top-level
`tools` entry. A declaration with the same name overrides the implicit tool.
`huginn config describe` marks automatically configured tools as `implicit`.

Agent tool lists can mix names and objects, for example:
`tools: [read_document, fetch, {name: websearch, params: {max_results: 5}}]`.

MCP references are keyed by server name. Use `mcp: {memory: [recall_memory_notes]}`
for an allowlist, or `mcp: {memory: {allow: [recall_memory_notes], inject: {agent: advisor}}}`
for per-agent settings. The object also accepts `delegate` and `bind`.
Server declarations under `mcp_servers` accept default `allow` and `delegate` lists.
An agent must still list the server, for example `mcp: {memory: {}}`, to inherit its
tools. An explicit `allow` or `delegate` replaces that entire default list; use
`{allow: [], delegate: []}` to clear both. The list shorthand replaces `allow` and
inherits `delegate`. Delegated tools must be in the effective allowlist.
The old list of `{server: ...}` references is removed.
Server `inject` and `bind` defaults apply to agent references and MCP asset sources;
local values override individual keys. A key shared by the effective `inject` and `bind` is rejected.
Local turns and Worker MCP lending use the same effective permissions and bindings.
Config upgrade hoists each permission list only when every agent consumer of that
server has the same effective value. Agents without a reference gain no tools.

### Validating a config file

The `huginn` command is the project's CLI. Run it as `uv run huginn ...` in a checkout; inside the container image it is on `PATH`, so `huginn ...` works directly. The `huginn config` and `huginn identities` commands below use it.

`huginn config validate [path]` loads a config file through the same path production uses.

- On success it prints a summary: agent names, tools, MCP servers, and channel routing. It never prints instructions content.
- On failure it exits 1 with a field-pathed error.
- When no path is given, it defaults to `HuginnSettings.config_file` (`HUGINN_CONFIG_FILE`, default `huginn.yaml`).

`huginn config schema` prints the `HuginnConfig` JSON Schema for editor completion (e.g. `yaml-language-server`).

`huginn config upgrade OLD.yaml -o NEW.yaml` converts a v0.13 config to the current
format. Without `-o`, YAML goes to stdout. PyYAML preserves key order but drops
comments. Environment variables stay unexpanded. A setting that cannot be converted
exits 1 and names its field path.

Upgrade accepts one self-contained file. A root containing `includes` is refused
before any included file is read or any output is written. `-o` names a file.
Every upgrade compares runtime behavior before and after conversion, including
preset inheritance, answer chains and budgets, tool and MCP permissions, assets,
model capabilities, routing, runner permissions, and media credentials. Differences
are listed by projection path with old and new values; no output is written.
The old projection uses the preset merge rules frozen from v0.13, while the new
projection uses the current loader's normalization and schema defaults.

Use `--rename-executors` to rename legacy executors to
`<owning-runner>/<old-name>/default`. Update the runner machines to the same names
before using the new config. Without this flag, legacy names are listed as errors.
Values equal to Pydantic defaults are omitted when their removal preserves behavior.
Executor allowlists and required union discriminators are retained.
Repeated agent execution chains become `p1`, `p2`, ... profiles; `--no-profiles`
keeps chains inline. Redundant default budgets and router models are also omitted
when the runtime projection proves that inheritance gives the same result.

`--check` validates the result with the production loader and the process environment.
The summary goes to stderr, alongside the before/after count of setting values
(YAML scalars and empty collections), so stdout stays valid YAML. Validation runs before writing the destination.


### How the config reaches production

The real config lives in the separate deployment repository, never in this one:

1. A kustomize `configMapGenerator` turns the config file into a Kubernetes `ConfigMap`, which is mounted at `/etc/huginn/config.yaml` inside the pod.
2. The same `ConfigMap` sets `HUGINN_CONFIG_FILE=/etc/huginn/config.yaml`, which is how the server finds that file instead of the default `huginn.yaml`.
3. Secrets stay out of the config file. A kustomize `secretGenerator` builds a Kubernetes `Secret` from an env file that is not committed, plus the database and Redis URLs, and the pod receives them as environment variables. The config refers to them through `${VAR}` interpolation or `value_from`.

There is no live-reload. A config change is applied by redeploying the manifests. The generated `ConfigMap` gets a new name when its content changes, so applying it rolls the pod and the new process reads the new file.

Preset overrides of `mcp`, `use`, `tools`, and `assets` replace the entire field.
For example, `mcp: {}` removes all MCP references inherited from a preset.

### Agent variables

Presets and agents accept `vars` with scalar JSON values, including `${ENV}` strings.
Variables merge by key through `extends`; the agent's own values win. Reference them
with `vars.<name>` in a server default, MCP reference, hook, asset source, or tool binding.
An undefined variable stops config loading and names the agent and reference.

```yaml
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

Bindings use the originating agent's variables for turns, subagents, and worker tools.
Hook and asset caches include the resolved values. `huginn config upgrade` consolidates
MCP hooks and asset sources that differ only in scalar arguments or injected values,
and moves those values into variables on their consuming presets or agents. It also
moves common child values into their parent preset. For majority values, differing
children keep explicit overrides, and the change must reduce the leaf count.
Consolidated asset sources receive a shared name. Hoisting repeats until the document
stops changing; the equivalence oracle checks each pass.

### Scoped agent assets

Assets are the skills, commands, subagents, and collaboration brief that an agent loads from a named library. Use this section when you want an agent to pick up those files from a memory service (over MCP) or from a directory on disk.

Declare named libraries in `assets.sources`. Enable kinds with an agent's `assets` list;
select a library and other settings in the corresponding per-kind block.

```yaml
mcp_servers:
  memory:
    transport: http
    url: https://memory.example/mcp
    inject: {agent: default}
    bind: {user: memory_scope}
assets:
  max_entries: 256
  sources:
    personal:
      kind: mcp
      server: memory
    local:
      kind: filesystem
      root: /opt/huginn/assets
      globs:
        skill: skills/**/SKILL.md
        command: commands/*.md
        subagent: agents/*/PROMPT.md
agents:
  advisor:
    description: Advice and planning
    instructions: Help the user plan their work.
    assets: [skills, commands, subagents]
    skills: {source: personal}
    commands: {source: personal}
    subagents: {source: personal, max_concurrency: 1}
    brief: {writable: false, source: personal}
```

#### Selecting a source

- An omitted source means `default`, never the first available library.
- `assets` defaults to an empty list. List any subset of `skills`, `commands`,
  `subagents`, and `brief`, without duplicates. The per-kind `enabled` key is removed.
- The first three selectors (`skills`, `commands`, `subagents`) default to `allow: []`.
- Once a selector is enabled, an empty allowlist offers all valid assets in that selected source and scope. A nonempty list narrows it.

#### Source kinds

| Kind | Fields | Notes |
| --- | --- | --- |
| `mcp` | `server`, `list_tool` (default `list_memory_notes`), `read_tool` (default `read_memory_note`), `globs`, `inject`, and `bind` | Default globs are `Agents/skills/**/SKILL.md`, `Agents/commands/*.md`, and `Agents/agents/*/PROMPT.md`. |
| `filesystem` | `root` and `globs` | Neither glob traversal nor symlink escapes are allowed. |

Rules for MCP sources:

- Binding resolves trusted turn identity, including the account's approved `memory_scope`. It does not assume that the display handle names an existing memory vault.
- Missing binding values withhold the library.
- Shared scopes require explicit injection.

Config interpolation and `value_from` work as elsewhere in the configuration.

#### Caching and refresh

- Discovery caches are keyed by source, kind, and the complete resolved binding. They have a 15-minute TTL and a bounded entry count.
- Concurrent refreshes share a read. Cancelling the last reader reclaims that work.
- Bodies and the fixed `Agents/AGENTS.md` path are read each time they are used.
- The public asset service's `invalidate(source)` permits controlled refresh. Inventory changes appear on the next interaction after refresh or expiry.
- Permission checks are repeated independently of inventory and menu caches.
- Config changes still require a restart.

#### Migrating from `skills.sources`

Existing `skills.sources` and legacy `skills.source` remain supported. Migrate one source at a time, preserving each name, role selector, injection, binding, and allowlist:

| Existing configuration | Asset configuration |
| --- | --- |
| `skills.source` | `assets.sources.default` |
| `skills.sources.<name>` | `assets.sources.<name>` |
| source `glob` | source `globs.skill` (copy the exact value) |
| source `kind`, `server`, `root`, `list_tool`, `read_tool`, `inject`, `bind` | same fields on the named asset source |
| `agents.<role>.skills.{source,allow}` | unchanged |
| `agents.<role>.skills.enabled: true` | add `skills` to `agents.<role>.assets` |

Migration rules:

- Distinct names may coexist during migration. Duplicate names across the old and new sections are rejected.
- A legacy source is never implicitly used for commands, subagents, or the brief.
- Real vault content and credentials belong outside this repository.
- Deployment config and manifests need the same migration before enabling the new capabilities.

### Personal commands and Telegram menus

A personal command is a prompt template that a user stores in their own asset source and runs as a slash command. Enable `commands` on an agent when you want users to call their own templates from Telegram or over HTTP.

#### Command files

A command is `Agents/commands/<name>.md`. Its frontmatter has a required `description` and an optional `name` and `agent`. The prompt is the body.

- Only `$ARGUMENTS` is replaced, verbatim. Without it, arguments are appended after the body.
- Built-in names are reserved.
- A template's agent must be authorized and use the same resolved source and scope as that template.
- Ambiguous names across sources are rejected.

#### Dispatch

- Telegram dispatch, personal `/help`, and menu discovery use one scoped resolver.
- Template commands enter the normal turn pipeline. They are also available to HTTP callers with a trusted asserted identity.
- Leading-slash text that names no command available to the sender remains ordinary input. Telegram still answers an unknown command itself.
- Mixed identity batches cannot borrow another sender's personal command.
- The original command remains attached to the expanded prompt for provenance. Template text cannot authorize a brief update.

#### Telegram menus

- Private menus use chat scope. Group menus use chat-member scope.
- Menus are recomputed on interaction, including after in-chat linking, and after inventory refresh.
- An external unlink or permission change is enforced at the next interaction. Menus never grant access.
- Telegram menu syntax and capacity can omit items. Those items remain available through `/help` and runtime authorization.
- Disabling commands withdraws a menu this process published at the next interaction. Menus published before a restart stay until commands are enabled again.

#### Menu synchronization details

- Menus are synchronized in the background only when an authorized agent enables commands, so a slow identity, inventory or Telegram call never delays the conversation.
- Publishing is serialized per bot, chat and member. While one run waits its turn, further requests for that menu are absorbed by it.
- Publishing deduplicates identical content and removes stale entries after a failed replacement.
- Publishing retries at most 3 times per interaction with backoff, and stops 30 seconds after the run starts.
- A failed sync remains eligible for retry.
- Shutdown waits briefly for running synchronizations, then cancels them.
- Restarting rebuilds these caches.

### Constrained subagents

A subagent is a child agent that the parent agent calls as a tool to handle one task. Enable `subagents` when an agent should hand work to a narrower prompt while staying inside the parent's limits.

#### Defining a subagent

`agent(name, task)` loads `Agents/agents/<name>/PROMPT.md`. That file has a required `description`, optional `model` and `tools`, and the instructions in the body.

- Additional descriptive metadata is retained by the asset layer.
- Execution limits, provider and MCP settings cannot come from vault frontmatter.
- `subagents.definitions.<name>` may instead define `description`, `instructions`, optional `model`, `tools`, `max_iterations`, `max_completion_tokens`, and `turn_timeout`.
- Config wins a name collision. The collision is logged as a warning when that scope's subagents are listed; the request itself does not fail.

#### Delegation rules

- List `subagents` in `assets` to discover vault definitions. Inline
  `subagents.definitions` also permit delegation when `subagents` is absent from the list.
- The default concurrency is 1. `max_concurrency` accepts positive integers.
- Every call shares the parent's semaphore, cancellation, and monotonic deadline, and reserves at least one parent iteration to collect the answer. Queueing and prompt reads spend that budget.
- Delegation uses its reserved deadline instead of the ordinary `tool_timeout`. Other tools keep their configured timeout.
- An external MCP tool is treated as delegation only when listed in that reference's `delegate`, which must be a subset of its `allow`. Such tools are never inherited by children.

#### What a child can and cannot do

- Children cannot delegate, update the brief, exceed parent iterations or output limits, or select another provider.
- Requested child tools must be a subset of those available to the parent.
- Children receive their task and instructions. They do not receive parent history, attachments, conversation document grants, or a separate stored conversation.
- Only completed final text returns to the parent. Intermediate drafts do not stream to the reader.
- Files a child produces are delivered with the parent's answer.
- Ordinary inherited tools can still have side effects.

#### Limits and logging

- Logs identify the parent turn and child execution without logging task or instruction text.
- There is no aggregate token or spending cap across children.
- The current streaming contract does not expose model token-usage counters.

### Collaboration brief

The collaboration brief is a short shared note, `Agents/AGENTS.md`, that the agent reads at the start of every turn. Enable it when the agent should carry recent agreements with the user from one conversation to the next.

The brief contains recent agreements, summaries and links. Current task progress belongs in Muninn's per-scope `HEARTBEAT.md`, which only its `update_task_heartbeat` tool writes. Detailed decisions and durable knowledge remain in their canonical notes.

#### Reading the brief

- Listing `brief` in `assets` reads the selected scope's `Agents/AGENTS.md` afresh each turn.
- The brief is disabled until listed in `assets`. `brief.writable` defaults to `false`,
  `brief.source` defaults to `default`, and `brief.writers` defaults to an empty list.
  `brief.writable` requires `brief` in `assets`; a config that sets only `writable` is rejected.
- The brief follows the static system prompt's cache breakpoint. It does not modify that static prefix.
- A missing brief is acceptable.

#### Letting the agent update the brief

`brief.writable` additionally permits `update_brief`, and only against an original, explicit user request to change the brief. The request must meet all of these conditions:

- It carries a matching message identifier.
- It contains an exact quote, within one sentence, that names `AGENTS.md`, the collaboration brief or 協作簡報 together with a change verb.

Huginn reads the sentence whole:

- A negation, condition, report or question before the brief is named denies the request. So does a later clause that retracts the change.
- Text after a colon or inside quotation marks is content to record.
- Polite forms such as 「可以幫我更新 AGENTS.md 嗎？」 still count.
- The check errs towards denying, so a request mixing content and instruction may need restating.
- Discussion, template text, tool output and child tasks do not authorize writes.

This language check is a conservative policy aid, not an infallible natural-language authorization mechanism. The server's scope, writable setting, managed tool boundary and version check are separate enforced restrictions.

Huginn blocks other ways of changing the file:

- Raw MCP brief wrappers are blocked.
- Generic memory mutations or property edits targeting the root `Agents/AGENTS.md` (or moving `Agents`) are blocked. Huginn assumes Muninn's default `Agents` directory.
- Other memory writes remain available.

#### Who may ask for a change

Who may ask for a change depends on the source binding.

| Source binding | Brief ownership | Whose request counts |
| --- | --- | --- |
| Binds a personal value (`account`, `actor`, `handle` or `memory_scope`) | The brief belongs to the sender. | Only the sender's own request. |
| Any other binding | The brief is shared. | The brief stays read-only unless `brief.writers` lists the handles whose requests may change it. |

#### Write requirements

- Writes require Muninn's versioned `update_agents_file` wrapper. It accepts `content`, `expected_version` and `expected_absent` alongside fixed `agent` and `user` bindings, and returns the new `version`.
- Existing reads must return a `version` when requested with `include_version: true`. Huginn negotiates this field through the read tool schema and preserves structured MCP metadata and error codes.
- Updates replace the entire file. Conflicts preserve it.
- The client rejects more than 200 lines or 65,536 UTF-8 bytes without truncation.
- The client audits success or failure against the originating message.
- The client disables writes when the service lacks this capability.
- The matching Muninn implementation is on its `feat/m7-briefs` branch and has not shipped yet. Roll it out before enabling writes.

#### Measurement

- The brief's byte/character count is logged without its content.
- Prefix stability is tested with fake models.
- Actual cached-token hits and incremental token cost require a later measurement against the selected provider. No paid model calls are part of ordinary tests.

#### Integration test

The integration test uses a locally built Muninn binary, independent loopback servers sharing a disposable vault, and a scripted model (no provider calls):

```bash
MUNINN_TEST_BINARY=/absolute/path/to/muninn/target/debug/muninn \
  uv run pytest tests/integration/app/features/briefs/test_muninn_brief.py -q
```

- Without that variable the test skips. It never falls back to a remote server.
- The test clears the server environment.
- It checks creation, next-turn reads, approved memory bindings, read-only enforcement, managed-path protection, and conflicting updates/initial creations across independent servers.
- Build the binary from Muninn's matching `feat/m7-briefs` branch before running it.

## Language and time zones

System notices, command replies, card labels and Telegram menus support `zh-TW`, `zh-CN`, `en`, `ja` and `ko`. Notices are stored as `author: system` events with `code` and scalar `params`, separate from agent text. Telegram sends notices silently with a localized prefix such as `[系統]` or `[System]`. HTTP clients receive structured notices and render them for their users.

A linked account's locale takes precedence over the sender's Telegram `language_code`, then `defaults.locale`, then `en`. Telegram Traditional Chinese tags (`zh-Hant`, `zh-TW`, `zh-HK`, `zh-MO`) select `zh-TW`; other Chinese tags select `zh-CN`. An unsupported Telegram language selects English. Time zones resolve from the linked account, then `defaults.time_zone`, then `UTC`.

```yaml
defaults:
  locale: zh-TW
  time_zone: Asia/Taipei
```

In a private Telegram chat, a linked user can send `/language zh-TW` or `/timezone Asia/Taipei`. With no argument, either command reports the current setting. An argument changes the account preference across its linked identities. Time zones must be IANA names. `PATCH /v1/identity` also accepts `locale` and `time_zone`; null clears that preference so resolution uses the defaults again.

The recipient's locale and time zone are resolved when a notice is enqueued. Its rendered delivery plan stays fixed during retries. Changing a preference affects later notices, without rewriting historical events or pending plans. Telegram menus refresh on interaction using the account's locale; group members can have different menus.

## HTTP API

HTTP clients write events, read conversations, and follow runs. Authenticate with `Authorization: Bearer <token>` from `api_keys`. A trusted application server may add `X-Huginn-User` after authenticating its user. An API key alone writes as a service; the asserted user writes as a user. An active attempt token writes as the agent attached to that run. Clients cannot supply event authors, account IDs, run authorship, or timestamps.

v0.14.0 replaces `/v1/chat`, `/v1/chat/turns/*`, and `/v1/messages/*` with event writes and conversation/run streams. The complete method-and-path inventory is [routes.json](tests/contract/routes.json).

### Targets and access

Telegram sends channel updates to `POST /webhooks/telegram`.

Requests use `target: {channel, chat}`. The public channel `http` selects the caller's own namespace. Each API key and asserted user has a separate namespace. An external channel must be configured and must name a chat. An API key bound with `messages: {channel, chat}` may omit its target; an explicit target must match the binding. Agent and executor allowlists still apply.

A foreign resource UUID and a missing UUID both return 404. Conversation and event reads enforce target binding and agent access. Run reads also enforce run permissions and executor access. Attempt credentials can access only their run's conversation; they cannot create schedules, manage conversation lifecycle, or change service-owned cards.

### Writing events and starting replies

| Request | Result |
| --- | --- |
| `POST /v1/events` | Accept a `message` or `card`; return 201 and `Location: /v1/events/{id}`. |
| `GET /v1/events/{id}` | Read an event and its current delivery receipt. |
| `POST /v1/events/{id}/revisions` | Replace supplied `text`, `blocks`, or `actions`; return 201. |
| `PUT /v1/events/{id}/retraction` | Retract a message or card and cancel its pending interaction. |
| `PUT /v1/events/{id}/reaction` | Set the caller's reaction with `{emoji}`. |
| `DELETE /v1/events/{id}/reaction` | Clear the caller's reaction. |

`POST /v1/events` accepts `text`, `attachments`, `agent`, `context`, `blocks`, `actions`, `urgency`, and `sensitive`. A card uses `kind: "card"` and decision actions. A message can set `respond: true` to start an agent reply; cards cannot. An event needs text or attachments. Unknown request fields are rejected.

```sh
curl -X POST "$HUGINN_URL/v1/events" \
  -H "Authorization: Bearer $HUGINN_TOKEN" \
  -H 'X-Huginn-User: alice' \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: question-42' \
  -d '{"target":{"channel":"http","chat":"research"},"text":"Review this change","respond":true}'
```

The response is an `EventReceipt`: `{version: 1, event, receipt, run}`. The public event includes its UUID, conversation UUID, sequence, kind, credential-derived author, UTC timestamps, related event/run/interaction IDs, content, and attachment metadata. Private owner and delivery payloads are excluded. Sensitive content is masked on reads.

`receipt` is null for HTTP-only events with no external delivery. Otherwise it contains the root `anchor_id`, this operation's `delivery_event_id`, `delivery_status` (`pending`, `sent`, or `failed`), nullable `external_message_id`, and mutation status. A committed pending or failed delivery is a successful HTTP acceptance. Read or replay the receipt to observe later delivery results.

For `respond: true`, input events, the native run, and its receipt commit together before the response. `run` contains the run UUID and URL. Follow `/v1/runs/{id}/events` for progress. A disconnected HTTP client does not cancel the run; cancellation uses `PUT /v1/runs/{id}/cancellation`. A busy conversation returns 409. `agent`, the API key's default agent or router, tool restrictions, and `max_completion_tokens` apply to the turn.

### Idempotency and delivery

Supply `Idempotency-Key` with 1–128 printable ASCII characters and no spaces when retrying an event write or mutation. Keys are scoped to the credential and operation; mutation keys also include the resource ID. Identical retries return 200 with the original event and run IDs and refreshed delivery state. They neither append another event nor start another model call. A different validated body under the same key returns `422 IDEMPOTENCY_MISMATCH`; an acceptance still in progress returns `409 IDEMPOTENCY_IN_PROGRESS`.

Event acceptance, the idempotency reservation, and the delivery plan share a PostgreSQL transaction. A failure before acceptance rolls them back. Accepted requests retain their receipt even if external delivery fails. Receipt and idempotency records are retained for 24 hours.

The outbox worker retries retryable Telegram and network failures. Permanent refusals record failure without undoing the event or releasing its key. A refused revision retains its new content and interaction state. A pending retraction temporarily prevents further edits; a permanent delivery refusal makes the message editable again. To close buttons after a refused retraction, cancel the interaction explicitly.

### Mutating service-owned content

Revisions accept only supplied fields. Send `actions: []` or `blocks: []` to remove them. Empty revisions and explicit null values are rejected. Replacing decisions cancels the old interaction and creates a new one; removing decisions cancels it without replacement. Text-only changes keep the current interaction. Repeated current-content revisions and repeated retractions are no-ops. A concurrent mutation of the same event returns `503 MESSAGE_MUTATION_BUSY` with `Retry-After: 1`.

Only the creating service API key, with its current target and agent permissions, may revise, retract, or cancel its content. An asserted-user or attempt credential cannot take over a service-owned event. Ownership is available for 30 days from creation. Use the creation event UUID to mutate a card; an interaction's own anchor may differ after replacement.

Each mutation appends a new event and owner snapshot. Existing event bodies remain unchanged. API owner snapshots determine content, interaction, closed label, and deletion state; system or agent display revisions do not overwrite them. Mutation receipt status is `updated`, `deleted`, `cancelled`, `unchanged`, `committed_delivery_pending`, or `committed_delivery_failed`.

```sh
curl -X POST "$HUGINN_URL/v1/events/$EVENT_ID/revisions" \
  -H "Authorization: Bearer $HUGINN_TOKEN" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: pr-42-summary' \
  -d '{"text":"PR merged.","actions":[],"blocks":[]}'

curl -X PUT "$HUGINN_URL/v1/events/$EVENT_ID/retraction" \
  -H "Authorization: Bearer $HUGINN_TOKEN" -H 'Idempotency-Key: pr-42-delete'
```

### Conversations and event streams

| Request | Result |
| --- | --- |
| `POST /v1/conversations` | Open a conversation segment for the target, closing the prior open segment; return 201. |
| `GET /v1/conversations` | List visible segments, including empty and closed segments. |
| `GET /v1/conversations/{id}` | Read its target, thread key, agent, timestamps, last sequence, and preview. |
| `PUT /v1/conversations/{id}/closure` | Close the segment and cancel its pending interactions; repeated closure keeps the first end time. |
| `GET /v1/conversations/{id}/events` | Read committed public events as JSON or SSE. |
| `GET /v1/runs/{id}/events` | Read provisional run progress as JSON or SSE. |

Closure preserves history and does not cancel runs. Mutations and output already bound to a closed segment may still append there.

All collection responses use `{data: [...], next_cursor: string|null}`. `limit` defaults to 20 and ranges from 1 to 100. Pass `next_cursor` back as `cursor`; null marks the end. Cursors belong to their resource, normalized filters, and caller scope. Invalid or cross-scope cursors return 400. Conversation lists use `(started_at, id)` descending; runs and schedules use `(created_at, id)` descending. Conversation events use sequence ascending.

For SSE, send `Accept: text/event-stream`. Conversation frames use `event: <kind>`, a decimal sequence `id`, and an `EventView` as data. `Last-Event-ID` resumes strictly after that sequence. Conversation streams contain committed events and remain readable after closure. They have no history-pruning expiry.

Run JSON items are `{seq, event, data}`. Both JSON `after` and SSE `Last-Event-ID` use `<epoch>:<seq>` from the retained Redis stream. These IDs are independent of conversation sequences. Run frames include routed agent, text fragments, tools, child runs, attachments, structured notices, and terminal `done`, `error`, or `cancelled` events. A terminal run closes its stream after retained frames are read. Expired history or a mismatched epoch returns `410 STREAM_EXPIRED` with a run resource link; reload committed conversation events for durable history.

Streams send a heartbeat comment every 15 seconds, `Cache-Control: no-store`, and `X-Accel-Buffering: no`. Errors before streaming use problem responses. A stream failure after headers sends an unnumbered `problem` frame and closes the connection.

### Interactions

`POST /v1/interactions` creates an `options` or `ask_user` interaction. It accepts `prompt`, choices with `label` and `value`, optional free text, links, agent, recipient account handle, expiry, context, and urgency. Target binding and idempotency apply. `GET /v1/interactions/{id}?wait=0..30` can wait for an answer, expiry, or cancellation.

`PUT /v1/interactions/{id}/answer` accepts a zero-based `{index}` or `{text}` and requires a linked `X-Huginn-User` authorized for that recipient. Repeating the same terminal answer succeeds without continuing the agent again; a conflicting terminal answer returns 409. Script-created interactions without an agent remain resolved.

`PUT /v1/interactions/{id}/cancellation` closes an owned pending interaction without starting a turn. An optional `{label}` sets the button label; otherwise a localized handled label is used. Repeated cancellation preserves the first label. Answered, consumed, or expired interactions return `409 INTERACTION_REFUSED`. Cancellation returns an `EventReceipt`, and button delivery may remain pending after the interaction is closed.

### Schedules

`GET` and `POST /v1/schedules`, plus `PATCH` and `DELETE /v1/schedules/{id}`, manage native turns and runner jobs. Creation takes a target, agent, prompt, timezone, and exactly one of `at`, `rrule`, or `cron`. `at` must include a UTC offset and is rounded to minute precision. Runner jobs accept an executor, kind, timeout, and maximum attempts; omitted kind defaults to `prompt` for a runner and `turn` for a native schedule.

Listing accepts target channel/chat, agent, cursor, and limit. External targets require chat. PATCH updates supplied fields; empty patches and null non-nullable fields are rejected. Changing a completed schedule's recurrence reactivates it and resets its count. Partial changes preserve its timing and state. Creation returns 201 with a Location header, PATCH returns 200, and DELETE returns 204. Every operation checks target, agent, run permission, and executor access.

### Files

Upload with `POST /v1/blobs`, using multipart field `file`. The 201 response includes `id`, `kind`, `mime`, `size`, and name. Add up to 10 attachments to an event as `{blob: "<id>"}` or inline `{data: "<base64>", name: "..."}`. Files are typed from their bytes. Voice notes are transcribed and documents read before a responding turn starts. Remote URLs are refused without fetching them.

Generated files are announced in run `attachment` frames with metadata and a relative `/v1/blobs/{id}` URL. Fetch the bytes using the same API key and asserted user. Missing, expired, or ungranted blobs all return 404. A failed grant emits an `attachment_unavailable` notice instead of a link. Unused uploads expire according to `blobs.retention.generated`.

### Errors

Every HTTP error uses `application/problem+json` with `type`, `title`, `status`, `detail`, `instance`, numeric `code`, named `error`, and nullable `request_id`. Validation problems also include field locations, messages, and error types. Sensitive input is excluded. Common refusals are 401 for invalid credentials, 403 for explicit ACL violations, 404 for hidden resources, 409 for busy/conflicting operations, 422 for invalid input, 413 for oversized files, and 415 for unsupported file types.

## Runs for runners

Huginn queues work that runs elsewhere, on machines that hold the agent subscriptions. A runner on such a machine pulls runs over HTTP; Huginn never connects to it.

Each run names its executors in order of preference. Names use `runner/harness/account`,
for example `workstation/codex/main`, with at least three nonempty segments and at most
200 characters without spaces. The first segment names a configured runner; that runner
alone may claim the executor. Further segments belong to the runner's harness and account
selection. The `runners` section declares each token once; `runners.<name>.executors`
is removed:

```yaml
runners:
  workstation:
    token:
      value_from:
        env: HUGINN_RUNNER_WORKSTATION
```

A runner token can only claim runs. It cannot chat with an agent or manage runs.

The executor migration backfills each existing attempt's position. Downgrading removes
model selections. It refuses while any run lists the same executor twice, because the old
schema allows each executor once per run; resolve those runs first.

### Who creates and manages runs

Agents, HTTP clients and the CLI all manage runs. Each sees only its own:

| Caller | Sees and cancels | May queue for |
| --- | --- | --- |
| An agent with a `runs` tool | Runs from the conversation it is answering | The tool's `executors` |
| An API key with `runs` | Runs from its conversations; with `X-Huginn-User`, only that user's | The key's `runs.executors` |
| `huginn runs` | Every run | Any executor a runner claims |

Localized run completion notices show the run kind and, when present, `output.summary` or `output.text` in a separate paragraph. Failure notices identify the run kind; read the run resource for its error details.

Every message a person sends is a run as well. A turn that Huginn answers itself is a `turn` run with `runtime` `api`; a turn delegated through an agent's `use` chain is the runner run it queues. The turn still answers at once, under the chat's lock, so it adds no wait. While it works, the chat's `/cancel`, `GET /v1/runs` and a steer through `POST /v1/runs/{id}/steers` treat it like any other run. In Telegram, steering by reply needs a progress message, and only a runner run posts one. Triggers and callbacks queue `api` runs too, and PostgreSQL `NOTIFY` wakes the worker that answers them. A trigger or callback turn whose worker died counts as a failed try, so one that keeps crashing its worker fails after three. A turn whose process stopped before it ended is failed by the sweep a minute after its timeout. For HTTP replies, the event receipt names the run so a client can steer or cancel it while it works. Huginn deletes the runs of finished chat turns it answered itself after seven days; the chat's messages stay.

Omit a tool or API key's `executors` allowlist to permit every executor under every
configured runner. An explicit empty list permits reading and cancellation without
queuing runner runs; `schedules.executors: []` still permits native schedules only.
A key without `runs` gets `403` on every runs request. Huginn rejects executor names
whose runner is not configured. A `runs` tool with no configured default needs an
explicit `executor` when creating work.

```yaml
tools:
  runs:
    kind: runs
    executors:
    - workstation/claude/main
    # Defaults: timeout_s 1800, max_attempts 2, notify finish.

api_keys:
  web-frontend:
    runs:
      executors:
      - workstation/codex/main
```

Executor entries in agent `use` chains and ordered lists in tools and API keys accept plain names
or single-key YAML mappings such as `{workstation/claude/main: claude-sonnet-5}`.
The model is a runner model name and does not use Huginn's LLM provider allowlist.
Tools and API keys use that configured model when the caller selects the executor
without choosing a model. Over HTTP, mix strings with objects:

```json
{"kind":"research","executors":["workstation/codex/main",{"executor":"workstation/claude/main","model":"claude-sonnet-5"}]}
```

The same executor may appear at several positions with different models, for example
`[{workstation/claude/main: opus}, {workstation/claude/main: sonnet}]`.
Exact duplicate executor/model pairs are rejected, including a plain name followed
by the same name with `model: null`. Attempts retain their selected position, so a
model cooldown can hand the run to the next model on the same account. A bare name
uses the first configured default model when an allowlist contains several for that executor.

The chosen model is stored with the run's executor and returned in `attempt.model`
on claim (`null` when unset), including later attempts and detail reads. Runners that
ignore this field keep their existing behavior. Scheduled runner work also preserves
the selected model. Claim requests continue to list plain executor names.

The `runs` tool takes one `action`: `create` (a `kind` and a `prompt`), `list`, `get`, `cancel` or `steer` (an `id` and the new instruction as `prompt`). `get` also shows the run's latest five events, so the agent can say how the work is going while the chat goes on. The tool manages the work beside the chat: `list` leaves out the chat's own turns, and the tool will not get, cancel or steer one. A `kind` uses `a-z`, `0-9` and `._:-`, and `turn` is kept for chat turns, for the tool, schedules and HTTP alike. Each run records what its chat hears when it ends: `failure` (the default for HTTP and the CLI), `finish` (the default for agents, which also reports success) or `none`. With `finish`, a run that succeeded also sends the chat the files its runner made, after the message. A file too large for the channel arrives as its `/v1/blobs/{id}` path instead.

### Managing runs over HTTP

API keys send `Authorization: Bearer` as for chat.

| Request | What it does |
| --- | --- |
| `POST /v1/runs` | Queues a run: `kind`, `executors`, and optionally `payload`, `timeout_s`, `max_attempts`, `priority`, `not_before`, `expires_after_s` (default a day; `null` waits forever), `conversation`, `notify`, `session`, `claim_timeout_s` (default 45) and `inputs` (up to 20 blob ids this caller uploaded with `POST /v1/blobs`). Answers `201` with `Location`. |
| `GET /v1/runs` | Lists runs newest first as `{"data": [...], "next_cursor": ...}`. Filters: `status` (repeatable), `kind`. Pages with `limit` and the opaque `cursor` from the last page's `next_cursor`. |
| `GET /v1/runs/{id}` | `{"run": ..., "attempts": [...]}`. `?wait=30` holds the answer until the run ends or the seconds pass. |
| `PUT /v1/runs/{id}/cancellation` | Cancels the run. Repeating it is safe; a run that already succeeded or failed answers `409`. A run Huginn answers itself stops its turn within two seconds. A chat turn then ends as cancelled: `/v1/runs/{id}/events` readers get `cancelled` and Telegram receives a localized cancellation notice A trigger or callback turn posts nothing. |
| `POST /v1/runs/{id}/steers` | `{"text": "..."}` gives a queued or running run a new instruction without starting another run. Answers `201` with the steer's `id`; a run that already ended answers `409`. A run Huginn answers itself, such as one a trigger or callback queued, takes its steers before its next model call; a steer that arrives while it writes its answer gets one more model call to apply it. A steer the run ended before taking is listed under `unapplied` in `GET /v1/runs/{id}` and by the `runs` tool's `get`, so an accepted steer is always either applied or reported. The steer records who gave it: the linked account behind `X-Huginn-User`, or in Telegram the person who replied. |

v0.11.0 renamed `/v1/jobs` to `/v1/runs`, the `job` fields of its answers to `run`, the tool kind `jobs` to `runs`, the API key setting `jobs` to `runs`, the `huginn jobs` commands to `huginn runs`, and the errors `INVALID_JOB` and `FORBIDDEN_JOBS` to `INVALID_RUN` and `FORBIDDEN_RUNS` (their codes, 15 and 16, stay). The old names are gone.

- `Idempotency-Key` on `POST /v1/runs` makes a retry return the first run with `200`. The same key with a different kind, executors or payload answers `409`. Keys are scoped to the caller.
- `conversation` ties an HTTP run to one of the key's chat conversations, so the agents answering there can see and cancel it.
- A run another caller cannot see answers `404`, not `403`.
- Every run carries a `workspace_key` for the runner to pick a worktree, directory or container by. `session` `shared` (the default) gives every run of one conversation the key `conv:<conversation id>`; `isolated`, or a run with no `conversation`, gets its own `run:<run id>`. Runs that the `runs` tool or a schedule queues are always isolated, so a long background run never holds up its chat's next turn. A run keeps its key across attempts. Runners claim one run per key at a time: the next run of a conversation waits in the queue until the attempt holding its workspace ends, while other keys go on. Huginn never touches the runner's files.

### What a runner does

Each claim creates an attempt and answers a token for that attempt only. Every later call for the attempt sends that token as `Authorization: Bearer`.

| Request | What it does |
| --- | --- |
| `POST /v1/attempts` | `{"executors": [...], "wait": 30}` with the runner token. Waits up to `wait` seconds for a run, then answers `201` with `{"attempt": ..., "run": ..., "token": ...}`, or `204`. |
| `PUT /v1/attempts/{id}/lease` | Extends the lease and answers `lease_until`, whether the run was cancelled, and its pending `steers` (`id`, `text`, `created_at`), oldest first. An optional `{"consumed": [steer ids]}` acknowledges the steers the harness took. |
| `POST /v1/attempts/{id}/events` | `{"events": [{"seq": 1, "event": "progress", "data": {"text": "cloning"}}]}` streams progress to the run's readers. `event` is one of `delta`, `progress`, `tool`, `segment`, `reaction` and `attachment`. Answers `{"accepted": <highest seq>}`. |
| `GET /v1/attempts/{id}/blobs/{blob}` | Downloads one of the run's `inputs`, or a file an earlier attempt of the run made, with its name in `X-Filename`. |
| `POST /v1/attempts/{id}/blobs` | Keeps a file the run made: the bytes as the body, its type as `Content-Type`, and optionally a URL-encoded `X-Filename`. Answers `201` with `blob`, `kind`, `mime`, `size`, `name` and the `url` the client that queued the run downloads it from. Files are limited to 20 MiB and kept for `blobs.retention.generated`. |
| `PUT /v1/attempts/{id}/result` | `{"status": "succeeded", "output": {...}}` or `{"status": "failed", "error": "...", "retry_after": 600}`. Add `"reason": "rate_limited"` when the subscription refused the work. Sending the same result again is safe. A `finish` notification quotes `output.summary`, or `output.text` when there is no summary. |

- Waiting claims and `?wait` reads wake on a PostgreSQL `NOTIFY`, and check again every 5 seconds in case they missed one.
- A lease lasts 90 seconds and never reaches past the run's `timeout_s`. An attempt that stops renewing is lost, and its run is queued again while attempts remain.
- A run fails for good when it runs past `timeout_s`, when its last attempt is lost, when its runner reports a failure without `retry_after` (or has no attempts left), or when nobody claims it before it expires.
- A background worker can use `ask_user` or `propose_action` once per attempt when the originating chat supports inline buttons and the worker has a linked account. After sending the request, end the turn and report `succeeded` with the harness session ID in `output.session`. Huginn returns `waiting_for_input` for both the attempt and the run. Release the worker slot and keep the workspace. A missing or invalid session ID fails the run.
- Once the linked account answers, the next sweep queues the same run for its original runner and executor. This also works when the answer arrived before the report. Skírnir resumes the saved session with the answer in `payload.prompt`. The payload includes `interaction_id` and `response`. The new attempt gets a fresh token and does not cost a retry. Cancelling the question cancels the run. An unanswered question that expires fails the run.
- Executors for a new run are tried in the run's order. The first may claim at once; each later one waits one more `claim_timeout_s` while the run stays unclaimed, so a run that names `[a, b]` goes to `b` after 45 seconds if no runner took it for `a`.
- A `rate_limited` failure rests its executor for `retry_after` seconds (5 minutes when absent), using Redis key `huginn:executor:cooldown:<executor>`. By default every model on that executor rests. Add `"scope": "model"` to rest only the attempt's executor/model pair; other models and runs without that model remain eligible. Resting choices no longer hold back later executors in the run's preference order. Only `rate_limited` rests a choice; any other failure says nothing about the account. A rate-limited attempt still counts toward `max_attempts`, and a run that has none left fails with the recovery time.
- A claimed run lists its `inputs` (`blob`, `mime`, `size`, `name`). An attempt reads only its own run's files: any other blob, and every request after the attempt ended, answers `404` or `409`. A file the run makes is granted to the run and to the conversation that queued it, and adds an `attachment` event to the run's stream. Huginn keeps no separate file store for runners.
- Each attempt numbers its events from 1. Huginn drops any `seq` it already has, so a runner that lost an answer sends the same events again. Huginn sets `executor` and `attempt` on every event itself, so readers always see where the work actually ran.
- The client that queued a run reads `GET /v1/runs/{id}/events` with the same API key and asserted user. JSON and SSE use the same `<epoch>:<seq>` IDs; resume SSE with `Last-Event-ID`. Claims add `attempt` frames, retries add `retry`, and a terminal run ends with `done`, `error`, or `cancelled`. The stream remains readable while the run is queued or running. Cancel with `PUT /v1/runs/{id}/cancellation`. Redis retains finished run streams for an hour; expired history returns `410 STREAM_EXPIRED`. An ended attempt can no longer append frames.
- Huginn repeats a steer on every renewal until the runner lists it in `consumed`, so a lost answer loses nothing. The runner injects each steer once by its `id` into the running harness session, then acknowledges it on the next renewal.
- An attempt that ended answers `409` to its token. A cancelled run tells its runner through the lease, and finishes when that attempt ends.
- The agent running a run calls back through the worker MCP server at `/v1/worker/mcp`, with the attempt token as its bearer token. `notify_user` sends a message to the chat the run came from.
- A run that an agent queued with its `runs` tool, or an agent turn delegated through a `use` chain, also gets that agent's MCP tools, under the servers' own tool names, and its built-in `reply_segment`, `present_options`, `ask_user`, `react`, `schedules`, `runs` and `create_callback` tools, under the names the agent gives them. Huginn builds them exactly as in chat, applying `params`, `allow`, `inject` and `bind`, so the remote agent reads and writes the same Muninn scope, replies in the same chat and cannot pick another; injected parameters stay hidden from it. Other built-in tools such as `fetch` and `browser` stay with Huginn's own turns, since a runner has its own network and shell. When the agent has no `schedules` tool, the run still manages the origin chat's schedules through Huginn's own. Huginn lists those tools once a minute per origin, so a burst of calls does not list every server each time. Runs from the CLI or the HTTP API get only `notify_user`.
- How many runs a runner holds at once is the runner's choice; Huginn hands out one per claim.

### Agents that run on a runner

Each agent's `use` chain lists what may answer, in order: API models (`provider/model`),
runner executors (`runner/harness/account`), or single-key executor/model mappings.
The first segment must name an LLM provider or runner; provider and runner names must
be distinct. A `use` string selects a shared profile; an inline list defines the chain
directly. Profiles and inline chains must be non-empty. Omitting `use` selects
`[defaults.model]`, which must then be configured.

Consecutive executor entries share one delegated run. When no runner can take that
run, Huginn tries the next entry. An API entry falls through only on a 429 or 5xx
before streaming starts; an error after output or tool calls began ends the turn.
An exhausted chain uses the unavailable reply. The former agent `model`, `runtime`
and `fallback` keys are removed. Subagent definitions keep their API `model`.

Agent budgets apply to every entry. Compaction and subagents use the first API model
in the chain, or `defaults.model` when the chain contains only executors. Router
candidates come from the channel or API key's `agents` list; `router.allowed` is removed.

```yaml
profiles:
  fast: [openai/gpt-5-mini]
  development:
  - workstation/codex/main: gpt-6.1-sol
  - workstation/claude/main
  - bifrost/claude-sonnet-5
agents:
  dev:
    description: Works in the repositories on the runner machine.
    instructions: You are dev, working for the person in this chat.
    use: development
    turn_timeout: 900
    claim_timeout: 45
```

- Each consecutive executor group queues a `turn` run over its entries, in order, with one attempt per executor, and waits for it up to the agent's `turn_timeout`. The chat's lock keeps one turn per chat running at a time. A turn that runs out of time cancels its run and appends a localized timeout notice. A failed run appends a failure notice; its error details remain in the run resource.
- A turn no runner claims within `claim_timeout` per executor plus 15 seconds expires, so the person learns that no runner is serving the executors instead of waiting out the whole `turn_timeout`. The window bounds only the wait for a claim: a run handed on after a rate limit or a lost runner gets a fresh window per executor, so each executor still in line has its turn before the run expires.
- When every executor is resting after a rate limit, or no runner claimed the turn, a following API entry answers the turn with Huginn's own model and says so first. Without another entry, the reply says no runner can take it and, when known, when the first executor is back.
- The answering model or executor is recorded in the agent event's `body.answering` metadata. Replies no longer append an `(answered on ...)` suffix.
- In Telegram, each attempt of an agent's run, a turn or one its `runs` tool or a schedule queued, posts a silent progress message once a runner claims it. The message names the executor and, from the second attempt on, the attempt number. Replying to it while the run is still going steers the run, the same as `POST /v1/runs/{id}/steers`, its Cancel button cancels that run, and `/cancel` cancels every queued or running run of the chat; `/cancel <run id>` cancels only that run, and anything else after `/cancel` cancels nothing. A slow Telegram holds the claiming runner for at most five seconds; past that the run goes on without its progress message. All three act at once instead of waiting behind the busy turn. The button needs Telegram to send button presses: run `huginn telegram set-webhook` again after upgrading, since v0.11.0 registers `callback_query` updates as well as `message`. A cancelled turn ends with a localized cancellation notice and does not fall back to the API. A reply sent after the run has ended starts an ordinary turn. Anyone in the chat can steer or cancel its runs.
- The payload is `{"prompt": ..., "instructions": ..., "session": ..., "sessions": {...}}`. `sessions` maps each executor to its last successful session in the conversation, since one harness cannot resume another's session; `session` is the first executor's. Huginn fills both in when a runner claims the turn, after the chat's previous turn ended, so turns sent back to back resume one session in order. The prompt joins the turn's message texts, with a voice note as its transcript and any other file as its one-line description. The files themselves are the run's `inputs`.
- Telegram starts its typing status before attachment downloads, compaction or routing. The status refreshes while the turn is being prepared and answered. A failed turn replies with a failure note.
- `present_options(prompt, choices, links?, expires_in_s?)` sends quick replies; `ask_user(question, choices?, free_text=true, expires_in_s?)` asks for an answer. Both return immediately. Do not repeat their content, or content sent by `reply_segment`, in the final reply; an empty final reply is fine. `reply_segment` accepts link and copy buttons; use `present_options` for decisions. Interactions expire after 24 hours by default (at most 7 days). Only the linked account whose turn asked may answer; the first answer wins. Telegram buttons lock after a successful answer. A numbered or case-insensitive label reply also answers; replying to an `ask_user` message accepts free text when enabled. With a Decision Model router, other messages may map to a choice or free-text answer using the router's confidence and margin thresholds; unrelated messages and model failures stay ordinary turns. Legacy decision buttons retain their text-reply behavior. `/new` cancels pending interactions, and another `ask_user` from the same agent replaces its previous question in that chat.
- To let a worker request approval, add a tool with `kind: propose_action` and include its name in the agent's `tools`. Only background workers running on behalf of a linked account can see it. `propose_action(prompt, payload)` shows the prompt and the full JSON object in the originating chat. Everyone in that chat can read it, so keep secrets out of both fields. The prompt can contain up to 1,000 characters and the combined JSON must fit in 3,500 UTF-8 bytes. Only the linked account can select Approve or Reject using the buttons. The worker receives an interaction ID. Either decision resumes the session. The decision alone grants no authority to execute the action. Huginn keeps approval tokens out of model prompts.
- The runner answers with `output` `{"text": ..., "session": ...}`. `text` is the reply. The last successful session for that agent and executor is handed back on the next turn, with events after its consumed-input cursor. A failed or cancelled report does not replace that session. A new chat, or one cleared with `/new`, starts with `session` `null`.
- During a delegated turn, the agent's `mcp` entries and its chat and run tools are lent to the run through the worker MCP server.

### Recurring schedules

HTTP clients with run permission can also manage schedules:

| Endpoint | Result |
| --- | --- |
| `GET /v1/schedules` | A `{data, next_cursor}` collection; optional `channel`, `chat`, `agent`, `cursor`, and `limit` filters. |
| `POST /v1/schedules` | Creates a schedule and returns 201 with its `Location`. |
| `PATCH /v1/schedules/{id}` | Updates supplied fields while preserving its status and run count. |
| `DELETE /v1/schedules/{id}` | Deletes an accessible schedule and returns 204. |

Creation takes `target: {channel, chat}` (optional for a bound key), `agent`, `prompt`, and exactly one of `at`, `rrule`, or `cron`. `timezone` defaults to `UTC`; `at` must include an offset and is rounded down to a UTC minute. Optional fields are `executor`, `kind`, `timeout_s`, and `max_attempts`. Omit `executor` for a native turn. The key must allow the agent and any requested executor. HTTP targets use `channel: "http"` and remain isolated by key and asserted user; configured external targets share schedules by target and agent.

PATCH accepts a nonempty subset of those fields. Only `executor` accepts null, to select native execution. Public schedule objects contain the target, agent, prompt, recurrence, timezone, next run, executor, kind, timeout, attempt limit, creation time, and ID; private execution context stays on the server. Inaccessible schedule IDs return 404.


Add a tool with `kind: schedules` and add its name to the agent's tools (see `huginn.example.yaml`). Set `executors: []` for native schedules only. Omit the allowlist to also permit any configured runner, or list specific runner executors. In Telegram, for example, ask “Run my morning briefing every weekday at 08:00 Asia/Taipei.” The agent uses `0 8 * * 1-5` and the IANA timezone `Asia/Taipei`.

- Omit `executor` to run a native agent turn in Huginn (which follows the agent's `use` chain) and deliver the reply to the original conversation. Like any turn, it holds the chat until it answers, and a scheduled turn the chat stops posts nothing; schedule long work with an `executor`, so the chat stays free while it runs.
- Pass an allowed `executor` (and `kind`) to queue a runner run carrying the originating `origin_scope`, so the run inherits the agent's scoped MCP tools and memory.
- The tool can create, list, replace or delete schedules in the current conversation. Updates take the full definition and recompute `next_run`. Deletion stops future runs.
- Apply the database migrations before starting the service. Huginn stores schedules in PostgreSQL and checks for due work every 15 seconds, coordinated across replicas by Redis. Missed runs older than the 5-minute grace window are skipped rather than re-run, and the schedule advances to its next future occurrence.

### Event triggers

Declare named webhook triggers under `triggers` (see `huginn.example.yaml`). Each GitHub trigger exposes `POST /webhooks/github/{name}`, verifies `X-Hub-Signature-256` against its configured secret, deduplicates by `(trigger_name, X-GitHub-Delivery)`, and stores the delivery in PostgreSQL.

Generic triggers accept `POST /v1/triggers/{name}` with their configured bearer token. Anonymous webhooks accept `POST /v1/webhooks/{webhook_id}` with a webhook token. Both queue accepted requests and return 202.

- A background worker claims due deliveries in a short database transaction (leasing them with `FOR UPDATE SKIP LOCKED`), runs the configured agent turn outside any database transaction, and delivers the reply to the configured channel and chat.
- `session: shared` (default) runs the turn in the target `(channel, chat)` conversation so follow-up replies carry the trigger's context; `session: per_delivery` isolates each delivery in its own conversation.

An agent can also hand out its own one-off callback URL. Give it a tool with `kind: create_callback`. The agent picks a note, how long the URL lasts and how many calls it accepts, up to the tool's `max_ttl_s` (default 7 days) and `max_uses` (default 10). Each `POST /v1/callbacks/{token}` brings its body and the note back to the chat that asked, as a new turn for the same agent. That turn answers for the person whose turn handed out the URL, with that person's memory and bindings. Set `base_url` to the address callers use to reach Huginn; without it the agent gets only the path. The worker above also starts when any tool has this kind.

```yaml
tools:
  callback:
    kind: create_callback
    base_url: https://huginn.example.com
```

## Deployment

The service ships as a container image at `ghcr.io/progamesigner/huginn`, built from the multi-stage `Dockerfile` at the repository root. The image is multi-arch (`linux/amd64` and `linux/arm64`), so a mixed cluster pulls the right architecture per node from a single manifest.

The runtime stage runs as a non-root user and defaults `HUGINN_SERVER_HOST` to `0.0.0.0` so the process binds inside the container. Override the `HUGINN_SERVER_` knobs (see [Server settings](#server-settings)) through the environment at deploy time.

### Image builds in CI

- The `docker` check builds the image on main pushes, pull requests and merge groups, then runs its entrypoints without pushing. It builds for the runner's architecture; main publishes build both supported architectures.
- After checks pass, each push to `main` publishes only `sha-<short>`. Pull requests never publish.

### Building and inspecting the image

Build and run it locally with:

```sh
docker build -t huginn .
docker run --rm -p 8000:8000 huginn
curl http://localhost:8000/healthz
```

Inspect the published multi-arch manifest with:

```sh
docker buildx imagetools inspect ghcr.io/progamesigner/huginn:latest
```

### Releasing

A release is a signed tag on `main`. Pushing the tag is the whole procedure, and there is nothing to click afterwards. `pyproject.toml` holds the version of record. CI refuses to publish a tag that disagrees with it or that points off `main`, so the bump and the tag travel together. Wait for the main publish workflow to succeed for that exact commit before pushing its tag. Tag CI checks the version and successful main publish, verifies the image's OCI revision, and promotes the existing image digest without rebuilding or repeating the full checks. It makes the GitHub release public after promotion succeeds:

```sh
# set version = "X.Y.Z" in pyproject.toml and commit it, then
git tag -s vX.Y.Z -m 'Release vX.Y.Z'
git push origin vX.Y.Z
```

Tag `vX.Y.Z` publishes these image tags:

| Image tag | Kind | Behavior |
| --- | --- | --- |
| `X.Y.Z` | Immutable | Names this release. |
| `X.Y` | Floating | Follows its patch releases. |
| `X` | Floating | Follows its minor releases. Withheld below `1.0.0`, where a floating `0` would claim compatibility across every minor release the project has yet to make. |
| `latest` | Floating | Follows the most recently promoted stable release. |

Tag naming rules:

- The leading `v` is stripped, so `v1.2.3` publishes `1.2.3` and not `v1.2.3`. Every stable release updates its applicable floating tags, including older versions released later.
- `vX.Y.Z` and the pre-releases `vX.Y.Z-alpha.N`, `vX.Y.Z-beta.N` and `vX.Y.Z-rc.N` are the only accepted spellings. A tag CI cannot read that way fails and does not publish. Build metadata (`+...`) is not accepted.
- A pre-release tag matches `pyproject.toml` however PEP 440 spells the same version, so `v0.12.0-rc.1` matches `0.12.0rc1` and `0.12.0-rc.1` alike. Other labels are refused because PEP 440 has no spelling for them.
- A pre-release is marked as one on GitHub and never becomes the latest release. Its image gets only its own tag, such as `0.12.0-rc.1`, and leaves `X.Y`, `X` and `latest` where they are.

Publishing a release does not deploy it. The manifests repository pins an explicit tag through kustomize `newTag`, so a rollout is a separate, deliberate change there. That change should pin an immutable `X.Y.Z` and not a floating `X.Y` or `X`, so that a pinned deployment cannot drift underneath itself.

## Upgrading from v0.13

This release changes the HTTP contract, configuration and conversation storage. Upgrade the service and its clients together. There are no aliases for removed HTTP routes.

### Breaking changes

| v0.13 request | v0.14 request or replacement |
| --- | --- |
| POST /v1/chat | `POST /v1/events` with `kind: "message"` and `respond: true`. |
| POST /v1/messages | `POST /v1/events` with `kind: "message"` or `"card"`. |
| PATCH /v1/messages/{id} | `POST /v1/events/{id}/revisions`. |
| DELETE /v1/messages/{id} | `PUT /v1/events/{id}/retraction`. |
| GET /v1/chat/turns/{id}/events | Committed history: `GET /v1/conversations/{id}/events`; live progress: `GET /v1/runs/{id}/events`. |
| PUT /v1/chat/turns/{id}/cancellation | `PUT /v1/runs/{id}/cancellation`. |
| POST /v1/interactions/{id}/respond | `PUT /v1/interactions/{id}/answer`. |
| POST /v1/interactions/{id}/cancel | `PUT /v1/interactions/{id}/cancellation`. |
| POST /v1/runs/{id}/steer | `POST /v1/runs/{id}/steers`. |
| POST /notify/github/{name} | `POST /webhooks/github/{name}`. Update GitHub's webhook URL. |
| POST /openai/v1/chat/completions; POST /anthropic/v1/messages | Removed. Clients must use the event API. |

Client changes beyond URLs:

- Send `target: {channel, chat}` instead of the old chat/message request shapes. Event authors and timestamps come from the credential and server. Use the event UUID returned at creation for later revisions and retractions, rather than a Telegram message ID. Discover conversation segment IDs through the conversation API; a run's `conversation` now refers to a segment, not the old chat row.
- Read `{version: 1, event, receipt, run}` after event writes. An HTTP-only event has no external receipt. External delivery states are `pending`, `sent` and `failed`; HTTP acceptance does not imply Telegram delivery.
- Treat `committed_delivery_pending` and `committed_delivery_failed` as accepted mutations. Telegram refusal leaves the event and API-owned content changes committed. Retry with the same `Idempotency-Key` to read the existing acceptance, rather than creating a second mutation.
- Parse `application/problem+json`, including `detail`, instead of the old error envelope's `message`. Collections return `{data, next_cursor}`. Follow the opaque cursor with the same caller and filters.
- Keep conversation sequence IDs separate from run stream IDs. Conversation SSE resumes with a decimal `seq`; run SSE resumes with `<epoch>:<seq>`. After `410 STREAM_EXPIRED`, reload committed conversation events. Run JSON streams now use the collection envelope too.
- Render `author: system` notices from `code` and `params`. Answering model/executor metadata replaces the old `(answered on ...)` text suffix. Telegram uses typing status and completed segments instead of live drafts.

Configuration changes:

- Qualify chat and decision model references as `provider/model`; remove separate model `provider` fields. Provider capabilities now use the built-in catalog and per-model overrides. The old provider-level `vision`, `documents` and `cache_control` lists are removed.
- Replace agent `model`, `runtime` and `fallback` with an ordered `use` chain or a shared `profiles` name. API models and runner executors can share a chain. Subagent definitions still use an API `model`. Router candidates come from the owning channel/API key's `agents`; `router.allowed` is removed.
- Name executors `runner/harness/account` and declare runner tokens once under `runners`. The old `runners.<name>.executors` list is removed. Executor/model selections belong to chain or allowlist entries. A runner must honor `attempt.model` to select a configured model; claims still send executor names.
- Use MCP mappings keyed by server name, and `assets` lists instead of per-kind `enabled` flags. `mcp`, `use`, `tools` and `assets` overrides replace the inherited field. Review preset inheritance after conversion. The converter also consolidates repeated hook and asset settings with `vars`.
- Convert a self-contained config with `huginn config upgrade`; roots containing `includes` are refused. Do not set `version: 3`: the loader accepts only `1` or `2`, with the marker optional.

History and session changes:

- Pushes replay in their actual event order. `/new` starts a new conversation segment. Compaction runs before model calls. Failed or cancelled reports keep the last successful session, with later events supplied on resume.
- Migration backfills events, delivery mappings and successful executor sessions. It renames unused tables to `legacy_conversation_turn`, `legacy_conversation_part`, `legacy_conversation_anchor` and `legacy_message_owner`; `legacy_conversation_session` is also retained. Their data stays for this release and is scheduled for removal in the next version. `message_push` remains active for idempotency and receipt caching.

### Operator steps

1. Inventory every HTTP caller, push/card producer, webhook sender and runner. Prepare the request, response, error and SSE changes above before cutover. Keep the v0.13 image, config and runner/client settings for rollback.
2. With the v0.14 CLI, convert a copy of the config using the production environment for validation:

   ```sh
   uv run huginn config upgrade huginn.v0.13.yaml -o huginn.v0.14.yaml --check
   uv run huginn config validate huginn.v0.14.yaml
   ```

   Add `--rename-executors` only when legacy executor names need conversion to `<owning-runner>/<old-name>/default`, and update those names on runner machines and client allowlists at cutover. The converter checks runtime equivalence before writing and refuses ambiguous or behavior-changing conversions. Review the output; YAML comments are lost. Keep credentials and real configs outside this repository.
3. Pause ingress and external producers, stop claiming new runs, and let active work finish. Stop all Huginn replicas and workers before migrating. Do not run v0.13 and v0.14 writers against the same database.
4. Back up the stopped PostgreSQL database and original config. Record `uv run alembic current`. Use the normal libpq connection environment for the backup; `HUGINN_DATABASE_URL` is the SQLAlchemy URL used by Huginn and Alembic.

   ```sh
   pg_dump --format=custom --file=huginn-v0.13.dump
   uv run alembic current
   uv run alembic upgrade default@head
   ```

   Run Alembic with the v0.14 code and `HUGINN_DATABASE_URL` pointing to the stopped service's database. The backfill takes table locks, so allow a maintenance window based on a rehearsal against a restored copy.
5. Deploy the immutable v0.14.0 image and converted config, update clients and runner names, and change each GitHub webhook URL from /notify/github/{name} to `POST /webhooks/github/{name}`. Keep its configured secret and delivery headers. The Telegram webhook URL stays the same.
6. Check `/healthz` and `/readyz`, then test one linked-user turn, a service push/card, a mutation, an interaction answer, a runner resume and a webhook delivery. Read the event and receipt after each write. Confirm conversation ordering, run progress, locale/time-zone preferences and runner model selection before restoring ingress and producers.

### Rollback

Keep ingress and writers stopped throughout rollback. Before the upgraded service has written anything, the v0.14 migrations can downgrade to the original revision recorded above. Migration backfills preserve existing dirty markers; their own writes do not require marker clearing. Use the v0.14 CLI for the downgrade, then restore the v0.13 image, config, clients, executor names and GitHub webhook URLs together.

After any v0.14 event, delivery, session, conversation or locale/time-zone change, the old tables may no longer represent the database. Dirty markers in `conversation_event_store_meta` make downgrade refuse rather than silently discard those changes. Clearing a marker is not a data conversion. The normal rollback after new writes is to restore the pre-upgrade database backup with the old deployment; changes made after that backup are lost. Preserve a copy of the upgraded database before restoring, and reconcile external messages and producer retries before resuming traffic.

An operator may deliberately clear the dirty marker only after reviewing the changes that will be discarded and explicitly accepting that loss. Do not put marker-clearing SQL in an automatic rollback. A downgrade can also refuse if a run lists the same executor more than once with different models, because v0.13 allows each executor only once per run. Resolve those runs or restore the backup.

## Identity administration

Huginn links external identities (a Telegram user, or a user ID asserted by an HTTP application) to a canonical account with its own memory scope. Registration is invitation-only: an operator chooses the target and approves the memory ownership before a recipient claims an account.

### Prerequisites

Identity linking requires PostgreSQL and a dedicated HMAC secret of at least 32 bytes:

- `HUGINN_DATABASE_URL` points to the migrated Huginn database.
- `HUGINN_IDENTITY_LINK_SECRET` is generated independently of database and legacy registration credentials. Store it in the deployment secret manager; never log or commit it.

### Issuing registration invites

```sh
# Verify that this user scope is unused in Muninn before authorizing fresh memory.
huginn identities registration-invite primary operator --new-user example-user --confirm-new-scope
# Continue an unowned, existing memory scope; the recipient chooses their handle.
huginn identities registration-invite http:web operator --existing-scope prior-memory
# Revoke an unused registration or link invite by the printed UUID.
huginn identities revoke <invite-id>
```

Memory options:

- `--new-user` locks both the approved handle and its new memory user scope. The operator must check Muninn before passing `--confirm-new-scope`: absence from Huginn's database does not prove that a vault is unused.
- `--existing-scope` locks the existing scope instead.
- These options are mutually exclusive.
- Neither option may name memory already owned by another Huginn account. That account must issue a link invite.
- Reserved names such as `default`, `shared`, `admin`, `system`, `root`, and `anonymous` cannot be new scopes or handles. An operator may explicitly authorize an unowned existing scope with such a name.
- The reserved names apply to account handles and to the Muninn user scope they create. They do not restrict the Muninn `agent` key or scopes that the config injects, such as a shared library with `inject: {agent: default, user: default}`.
- Live invitations reserve their scope until expiry or revocation.
- Registration expires in 10 minutes by default, with a maximum lifetime of 1 day.

Targets and credentials:

- Targets are configured channel names or API key names. Use `channel:<name>` or `http:<key-name>` when a name is ambiguous.
- An invite cannot be redeemed through a different provider or realm.
- Only the operator CLI issues registration invites. Self-service `/invite` always links the sender's existing account.
- The credentials are printed once, and only their HMAC digest is stored.

### Registering from Telegram

In a Telegram private chat, send `/register <code>` or open `https://t.me/<bot>?start=register_<token>`, then send `/iam <handle>` to finish registration.

| Command | Effect |
| --- | --- |
| `/register <code>` | Starts registration with an invite code. |
| `/iam <handle>` | Finishes registration. On a linked identity, `/iam` reports its existing handle. |
| `/identity` | Reports the link. |
| `/invite <target>` | Issues a 10-minute link code. |
| `/displayname <name>` | Updates the display name independently. |

Identity commands refuse group chats and answer "Manage your identity in a private chat." A group member registers or links in a private chat with the bot. The identity belongs to the Telegram user rather than the chat, so the same person is recognized in groups afterwards. Legacy `link_<token>` deep links remain supported.

### Registering over HTTP

HTTP clients use the same bearer token as chat and send `X-Huginn-User` with the application's stable user ID (1 to 256 printable characters). Identity resolves as `(http, API key name, asserted ID)`. The API key holder is trusted to assert this ID; the header is not an individual login credential.

- `POST /v1/identity/claim`: `{"code":"...","handle":"example-user","display_name":"Example Person"}`.
- `POST /v1/identity/link`: `{"code":"..."}` for an existing account's link invite.
- `GET /v1/identity`: show the current link.
- `POST /v1/identity/invite`: `{"target":"primary"}` to link your own account.
- `PATCH /v1/identity`: update `display_name`, `locale`, or `time_zone`, for example `{"display_name":"New Display Name","locale":"zh-TW","time_zone":"Asia/Taipei"}`. Null clears a locale or time-zone preference.

### Redemption rules

- Claim and link requests reject extra fields, so recipients cannot change the invite's target or memory mode.
- Account creation, external identity, memory binding, and invite consumption commit together.
- Repeated successful redemption by the same external identity is safe. Another identity cannot reuse the code.
- Expected registration failures leave an audit record without gaining memory access.
- Handles use `[a-z0-9._-]{1,64}`, excluding `.` and `..`. Migration refuses incompatible existing handles before altering the schema.

### Asserted users over HTTP

- HTTP requests honor `X-Huginn-User`.
- Asserted users get separate conversation namespaces within the application. Use `target.chat` to name a thread.
- Omitting the header retains the existing machine actor and conversation namespace.
- File grants follow the exact HTTP conversation scope. Existing key-only grants remain accessible to machine requests made without an asserted user. To use a legacy attachment in an asserted-user conversation, upload it again as that user.
- The application must enforce its own user authentication and file access policy.

### Memory scope binding

- Accounts retain their approved memory user scope.
- Binding `user: memory_scope` selects it explicitly. Deployed `user: handle` bindings also use that approved scope.
- Other `handle` bindings retain the actual handle.
- The agent axis remains controlled by source configuration.
- Unlinked senders have no personal memory binding.
- Handle renaming and memory migration are not supported.

### Administering accounts directly

Operators can still administer canonical accounts and existing links directly:

```sh
huginn identities user create alice "Alice Example"
huginn identities invite alice telegram primary 10m operator --bot-username huginn_bot
huginn identities list alice
huginn identities unlink telegram primary 123456789
```

Service bindings, such as the values that `binding.<service>.<key>` sources inject into tools, have their own commands. Each change is checked and written to the identity audit log:

```sh
huginn identities binding set alice gna identity 42 --approved-by operator
huginn identities binding set alice gna team blue --shared --approved-by operator
huginn identities binding list --user alice --service gna
huginn identities binding remove alice gna identity --removed-by operator
```

Bindings are exclusive by default, which means no other user may hold the same value. `--shared` lets several users hold a value, but a shared binding cannot use a value that someone else holds exclusively. Service and key names use lowercase letters, digits, `_` and `-`. A value may use only the characters that turn-time binding accepts (letters, digits, `.`, `_`, `:` and `-`). A `muninn user` value must also be a valid memory scope and must not be another user's handle.

### Legacy registration cutover

1. Apply all Huginn migrations and create the required canonical users.
2. Do not import Windmill `c_agent_channel.users[]` or any other legacy channel-to-user mapping.
3. Deploy the new identity resolver. Unlinked senders remain isolated anonymous principals and are not denied access merely because they are unlinked.
4. Issue a fresh invite to each user and have them relink through the vendor-verified account.
5. Verify links with `huginn identities list <handle>`, then retire the legacy registration flow and its shared registration secret.

## Development

### Dependencies

Dependencies go through uv. Add them with `uv add <pkg>==<version>`, always pinned to an exact version, never a floating specifier like `^` or `latest`. `pyproject.toml` states what the project wants, and `uv.lock` records the exact tree that satisfies it. Both belong in git.

### Tests

Tests run with `uv run pytest`.

| Directory | Marker | External resources |
| --- | --- | --- |
| `tests/unit/` | No marker. | None. These tests must pass without network or database. |
| `tests/integration/` | `pytestmark = pytest.mark.integration` at file level. | May require real resources (PostgreSQL, Redis, network). Deselect them with `-m 'not integration'`. |

Async tests need no decorator: `asyncio_mode = "auto"` treats every `async def test_*` as an asyncio test.

### Database integration tests

The database integration tests apply the Alembic migrations to a scratch database once. They then wrap each test in a transaction that is rolled back on teardown, so no test leaves state behind.

The tests resolve their database three ways, in order:

1. An explicit `HUGINN_DATABASE_URL`. This is the CI path.
2. Otherwise, a throwaway `postgres:16` container started via [testcontainers](https://testcontainers.com/) when Docker is reachable.
3. Otherwise, they skip.

So locally, with Docker available, `uv run pytest -m integration` just works: the container is created and torn down automatically. The devcontainer enables the Docker socket through the `docker-outside-of-docker` feature (rebuild the container once to pick it up).

To run them against your own PostgreSQL instead of a spun container, set the url explicitly:

```sh
HUGINN_DATABASE_URL=postgresql+asyncpg://huginn:huginn@localhost:5432/huginn_test uv run pytest -m integration
```

### Migrations

Migrations are organized under `migrations/<domain>/revisions/`. Each domain maps to one fixed `(database connection, PostgreSQL schema)` pair in `migrations/env.py`.

The current lineage lives in `migrations/default/revisions/`. Its revisions explicitly target the `public` schema and store their history in `public.migrations`. Apply it against `HUGINN_DATABASE_URL` with:

```sh
uv run alembic upgrade default@head
uv run alembic downgrade default@base
```

A future domain or schema gets its own revision directory, root branch label, and version-table schema. Add that directory to Alembic `version_locations`; do not select the target through runtime `-x database` or `-x schema` arguments.

### Type checks

Types are checked with `uv run ty check`. All rules run at error severity.

### Reproducing CI locally

CI runs the same checks as a local run. The `lint` check runs every pre-commit hook on every file, and a hook that changes a file fails it. To reproduce the whole pipeline before pushing:

```sh
uv run pre-commit run --all-files && uv run pytest -m 'not integration'
```

## Architecture

This section describes how the code is organized and which rules the architecture tests enforce. Read it before you add a provider, a feature, or an extension.

### Dependency injection container

Runtime objects are wired through a homemade DI container in `lib/container`.

- `Container` itself only knows bind, resolve, contribute and collect, and lifecycle. It has no request scopes.
- The application object `App` in `app/core/application.py` extends it with `build(*providers)`, which registers providers in dependency order, and `running_in_mode(*modes)` for mode checks.
- Long-lived resources are bound as shared managers. The lifespan opens the container on startup and closes created instances in reverse order on shutdown.
- Endpoints receive container objects with `Depends(Provide(SomeType))` from `app.core.dependencies`.

`create()` in `bin/server.py` builds `App().build(SettingsProvider(), BootstrapProvider(), HuginnProvider(), HuginnEndpointProvider())` and returns the FastAPI app that `RouterProvider` assembles. `bin.server:create` is the sole ASGI factory entrypoint.

### Providers

- Each provider subclasses `ProviderContract` with a `__call__(container)` method and an optional `dependencies` tuple of provider classes.
- A provider takes no constructor arguments. Options come from `HuginnSettings`, so a provider wires the same whether it is listed or pulled in transitively.
- `SettingsProvider` binds settings only when none are bound yet. A test uses this to pin its own settings before calling `build()`.
- Providers live next to what they wire: core plumbing in `app/core/providers`, each feature slice in its own `providers.py`.
- Within a feature the providers are split. A `*Provider` binds services, and a sibling `*EndpointProvider` or `*CommandProvider` only mounts routes or commands on top of it.

`app/providers/` is the single composition root above both `app/features` and `app/exts`:

| File | Role |
| --- | --- |
| `features.py`, `endpoints.py` and `commands.py` | Hold the aggregates `HuginnProvider`, `HuginnEndpointProvider` and `HuginnCommandProvider`, which compose through `dependencies` alone. |
| `contributions.py` | The only place that fills a registry. |
| `telegram.py` | Hands the Telegram transport (its gateway factory and webhook route) to the feature that uses it. |

### Registries

Registries are built once and never change.

- A provider declares an item with `container.contribute(Item, factory)`.
- The registry's owner binds the registry from `container.collect(Item)`.
- The factories run at first resolution, so `SectionRegistry`, `ToolRegistry`, `ToolSourceRegistry`, `ChannelRegistry`, `CommandRegistry` and `BlobReferenceRegistry` see every contribution whatever order the providers ran in.
- An architecture test keeps `contribute` out of everything but `app/providers/`.

### Database access

Database writes take their transaction explicitly. `DatabaseContract` offers `session()` for reads, `transaction()` for writes (commit on a clean exit, roll back on an error) and `ping()`. A service opens one and hands it to the repositories it builds.

### Swapping implementations in tests

Tests swap implementations at the container level in one of three ways:

- Build an `App` from a different provider list.
- Copy the wiring into a fresh container with `container.to(Container)`.
- Wrap a call in `container.use(SomeType, fake)`.

### Feature boundaries

Which feature may import which is read off the wiring instead of being declared beside it.

- A feature may name another only when one of its providers depends, directly or transitively, on one of the other's providers.
- The feature graph this yields must stay acyclic.
- Both rules run in `tests/architecture/test_architecture.py`. Declaring the dependency in `providers.py` is what licenses the import, so the two cannot drift.

A feature exposes its public face and nothing else:

- The public face is `config` (the sections other sections validate their references into), `contracts`, `entities`, `exceptions`, and `providers`.
- Reaching into `services`, `repositories`, `sources`, `schemas`, or any other slice fails the check, and there is no exception list.
- A feature that needs more than another's public face needs a contract on the other side.

Naming and placement inside a feature:

- A feature's contracts front its services and are named `*ServiceContract` (`TurnServiceContract`, `TranscriptServiceContract`, `BlobServiceContract`), never a repository.
- Extension points a feature invites others to implement (`Tool`, `ToolSource`, `BlobReferenceSource`) carry no `Contract` suffix.
- `agents/contracts.py` declares `Tool` and `ToolSource`. `tools`, `mcp` and `skills` implement them and contribute their sources at the root, so `agents` never imports any of them.
- A feature's `entities.py` holds domain values built on `AppEntity` (anything with an identity) or `AppValue` from `app/core/schema.py`, strict and frozen like the `lib/llm` values.
- HTTP shapes live in the feature's `schemas.py` on `AppRequest` / `AppResponse`, and the ORM records sit behind `sources/`.

### What belongs in `app/core` and `lib/`

- `app/core` stays out of the feature rules. It holds only what the whole application needs: the config mechanism, the container plumbing, and providers for HTTP, Redis, Postgres, the LLM router, the clock, and logging.
- A capability that only some features use is a feature of its own, however infrastructural it looks. It owns its config section, its providers, and its contracts. `app/features/mcp` is exactly that: it is configured by `mcp_servers` and consumed by `agents` and `skills`.
- Packages under `lib/` never import one another, which an import-linter `independence` contract enforces.
- Where one `lib/` package needs another's capability, it declares the narrow shape it uses. `lib/llm`, `lib/decision` and `lib/mcp` each take an `HTTPConnector` that `HTTPClientManager` satisfies structurally.

### Extensions

- Extensions under `app/exts` hold vendor vocabulary and transport only: clients, payload types, exceptions, and for a transport its inbound endpoints and its gateways. They never hold providers or wiring. Which file names an ext uses is left to review.
- A feature reaches an ext only from its `repositories` or `sources`, and never names a vendor payload type.
- A transport is the other direction. It implements an `app/contracts` contract, and `app/providers/` wires it to the feature, so the feature is handed `ChannelGatewayFactoryContract` and never imports the ext.
- Inbound traffic from a vendor is a feature concern. The payload shape stays in the ext, while the signature check and the dispatch live in a feature slice that can reach the domain above it.

`app/exts/telegram` plus `app/features/channels/telegram` is the working example. A payment callback belongs in the same shape: one third-party webhook route under `/webhooks`, a registry mapping vendor kind to config model, and a per-vendor slice beneath it.

### Logging

Logs form a single structlog pipeline. By default it writes JSON lines on stderr, and stdout stays reserved for command output. It writes colored console lines when `configure_logging` gets `develop=True`.

How the pipeline is set up:

- `configure_logging` in `lib/observability` also bridges stdlib logging into the same processors, so third-party records come out in the same shape and carry the same request context.
- Its `capture` and `silence` parameters take logger names to route through the root pipeline or drop entirely.
- Nothing outside `lib/observability` looks a logger up, by `logging.getLogger` or `structlog.get_logger`. An architecture test holds that line.
- `LoggingProvider` owns the policy. It maps the container's `running_in_mode('dev')` to `develop`, captures the uvicorn loggers, silences uvicorn access logs, and binds `Logger` in the container.

How code gets a logger:

- Endpoints take one with `Depends(Provide(Logger))`.
- Services receive one at construction time and tag it with `.bind(component=...)`.
- Code under `lib/` is handed a logger the same way, typed as structlog's `BoundLogger` so no lib package depends on another. `configure_logging` formats the printf-style arguments those calls pass.
- `RequestContextMiddleware` binds a short `request_id` into structlog contextvars and onto the request for every request except the paths in `HUGINN_UNTRACED_PATHS` (the health probes by default). Every log line downstream carries it automatically.

What must stay out of the logs:

- Never log tokens, Authorization headers, or full message bodies.
- A webhook lands a receipt before it parses anything. That receipt carries metadata only: channel, byte count, and a truncated sha256 of the payload.
- The payload bytes reach the log on exactly one path: when the reader cannot parse them at all and nobody can fix that without seeing them.
- Vendor readers set `hide_input_in_errors`, so a logged validation failure says what was wrong without quoting what arrived. A payload gets into a log line only when a caller deliberately puts it there.
- `develop=True` is a data boundary, not a formatting switch. It drops the root level to DEBUG, where vendor SDKs log their full request bodies, including prompts and conversation history. `HUGINN_ENVIRONMENT` must therefore never be `dev` anywhere real traffic lands.

### Error handling

Errors follow four rules.

1. Expected failures and absences are return values.
   - A repository answers `T | None`.
   - A service answers `Result[T, E]` (`Ok` / `Err` from `lib/result`) whose `Err` holds an `*Error` instance.
   - `Option[T]` (`Some` / `Nothing`) is for chained operations, or for when "not found" and "found an empty value" need to stay distinct.
2. Only unrecoverable failures raise: programming errors, broken invariants, and infrastructure that cannot continue.
3. HTTP boundaries convert uniformly.
   - An endpoint calls `.unwrap()` on a `Result`, which raises an `Err`'s error.
   - Every error the API answers with subclasses `AppError` in `app/core/exceptions.py`, with a `status` and a `code` from the single `Code` table in `app/core/codespaces.py`. In that table the number is the code and the name is the error, so no two errors share one.
4. A single set of exception handlers is the only place that turns an exception into an RFC 9457 `application/problem+json` response with `type`, `title`, `status`, `detail`, `instance`, `code`, `error` and `request_id`.
   - The handlers are wired through `RouterManager`'s `exception_handlers` constructor argument.
   - Request validation failures add `details` naming where and what was wrong, never the input that arrived. Nothing else carries details.

Until `ty` narrows a generic class inside `match`, test `isinstance(result, Err)` or `isinstance(result, Ok)` first and read the other case on the fall-through, where the type arguments survive.

## License

The source code and documentation for Huginn are licensed under the [Apache License 2.0](LICENSE). Third-party materials retain their own licenses.

Copyright (c) 2026 Yang Sheng Han
