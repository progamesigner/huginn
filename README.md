# Huginn

[![CI](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml/badge.svg)](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml)

Huginn is a self-hosted agent harness. It runs as a long-lived FastAPI service that owns the agent loop, the tool registry, MCP client connections, and response streaming.

Plain LLM chat is stateless: you send a message, you get one back, and nothing carries over. Huginn turns that into a persistent agent service with state, tools, and memory. Conversations are stored in PostgreSQL, messages come in over multiple channels (Telegram first), and each request is routed to the right agent. New tools and skills plug in without changes to the core.

Configuration and secrets, including agent names and instructions, never live in this repository. That boundary keeps the code itself safe to publish.

## Contents

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Configuration](#configuration)
  - [Secrets](#secrets)
  - [Choosing the LLM](#choosing-the-llm)
  - [Validating a config file](#validating-a-config-file)
  - [How the config reaches production](#how-the-config-reaches-production)
  - [Scoped agent assets](#scoped-agent-assets)
  - [Personal commands and Telegram menus](#personal-commands-and-telegram-menus)
  - [Constrained subagents](#constrained-subagents)
  - [Collaboration brief](#collaboration-brief)
- [HTTP chat API](#http-chat-api)
- [Runs for runners](#runs-for-runners)
- [Deployment](#deployment)
  - [Releasing](#releasing)
- [Identity administration](#identity-administration)
- [Development](#development)
- [Architecture](#architecture)
- [License](#license)

## Requirements

- Python 3.15
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL, for conversations, file storage and identities. Point `HUGINN_DATABASE_URL` at it and apply the migrations (see [Migrations](#migrations)) before starting the server.
- Redis, for the per-conversation locks of Telegram and the HTTP chat API, and for Telegram update deduplication. Point `HUGINN_REDIS_URL` at it.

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

## Configuration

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
Set `vendor: gemini` on an `images` or `speech` tool to use native media generation
through `generateContent`. The tools default to Google's API host; an explicit
`base_url` overrides it. The image sizes select aspect ratios (1:1, 3:2 or 2:3),
not exact pixel dimensions. Gemini ignores image `quality` with a configuration warning.
Speech accepts a Google voice name, supports `format: opus`, and converts mono 16-bit
PCM or WAV to ogg/opus using ffmpeg. Gemini speech configuration fails at startup if
ffmpeg or its libopus encoder is missing. The Docker image copies a pinned
[static ffmpeg build](https://github.com/wader/static-ffmpeg) with libopus; its
documentation and component versions live under `/usr/local/share/doc/ffmpeg`.
Local installs need an ffmpeg build with libopus. See the commented examples in
`huginn.example.yaml`; existing OpenAI tool settings keep their defaults.

Which LLM answers is a `(provider, model)` pair. Huginn resolves it the same way everywhere a model can be named: `agents.<name>`, `defaults`, `channels.<name>.router`, and `api_keys.<name>.router`.

- Naming a `model` alone means "whichever provider offers it". This was the behaviour before providers could be pinned.
- Adding `provider` demands that exact provider, and that provider must list that model. This lets one model name reach two routes (native Anthropic and a gateway, say).
- `defaults.provider` backs `defaults.model` and nothing else. An agent that names its own `model` does not inherit `defaults.provider`, because the default provider has no reason to offer a model the default never mentioned.
- A model that several providers offer cannot be reached by name alone. Huginn refuses that at startup and lists the contending providers. It does not resolve the name to whichever provider happened to load last.

### Validating a config file

The `huginn` command is the project's CLI. Run it as `uv run huginn ...` in a checkout; inside the container image it is on `PATH`, so `huginn ...` works directly. The `huginn config` and `huginn identities` commands below use it.

`huginn config validate [path]` loads a config file through the same path production uses.

- On success it prints a summary: agent names, tools, MCP servers, and channel routing. It never prints instructions content.
- On failure it exits 1 with a field-pathed error.
- When no path is given, it defaults to `HuginnSettings.config_file` (`HUGINN_CONFIG_FILE`, default `huginn.yaml`).

`huginn config schema` prints the `HuginnConfig` JSON Schema for editor completion (e.g. `yaml-language-server`).

### How the config reaches production

The real config lives in the separate deployment repository, never in this one:

1. A kustomize `configMapGenerator` turns the config file into a Kubernetes `ConfigMap`, which is mounted at `/etc/huginn/config.yaml` inside the pod.
2. The same `ConfigMap` sets `HUGINN_CONFIG_FILE=/etc/huginn/config.yaml`, which is how the server finds that file instead of the default `huginn.yaml`.
3. Secrets stay out of the config file. A kustomize `secretGenerator` builds a Kubernetes `Secret` from an env file that is not committed, plus the database and Redis URLs, and the pod receives them as environment variables. The config refers to them through `${VAR}` interpolation or `value_from`.

There is no live-reload. A config change is applied by redeploying the manifests. The generated `ConfigMap` gets a new name when its content changes, so applying it rolls the pod and the new process reads the new file.

### Scoped agent assets

Assets are the skills, commands, subagents, and collaboration brief that an agent loads from a named library. Use this section when you want an agent to pick up those files from a memory service (over MCP) or from a directory on disk.

Declare named libraries in `assets.sources`. Each agent selects its own source for `skills`, `commands`, `subagents`, and `brief`.

```yaml
assets:
  max_entries: 256
  sources:
    personal:
      kind: mcp
      server: memory
      inject:
        agent: default
      bind:
        user: memory_scope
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
    skills: {enabled: true, source: personal}
    commands: {enabled: true, source: personal}
    subagents: {enabled: true, source: personal, max_concurrency: 1}
    brief: {enabled: false, writable: false, source: personal}
```

#### Selecting a source

- An omitted source means `default`, never the first available library.
- The first three selectors (`skills`, `commands`, `subagents`) have `enabled: false` and `allow: []` defaults.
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
| `agents.<role>.skills.{source,enabled,allow}` | unchanged |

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

- Delegation requires `subagents.enabled: true`.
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

- `brief.enabled` reads the selected scope's `Agents/AGENTS.md` afresh each turn.
- `brief.enabled` and `brief.writable` default to `false`, `brief.source` defaults to `default`, and `brief.writers` defaults to an empty list. `brief.writable` requires `brief.enabled`; a config that sets only `writable` is rejected.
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

## HTTP chat API

A browser front end talks to Huginn over HTTP and receives the answer as a stream of Server-Sent Events. Three surfaces sit on the same service, the same authentication, and the same turn pipeline. Only the wire dialect differs, so an agent gains all three at once.

| Surface | Path | Shape |
| --- | --- | --- |
| Native | `POST /v1/chat` | `event: opened \| routed \| run \| delta \| tool \| attachment \| unfinished \| done \| cancelled \| error`, each with a JSON payload |
| OpenAI-compatible | `POST /openai/v1/chat/completions` | `data: {chat.completion.chunk}` … `data: [DONE]`, or one `chat.completion` body when `stream` is false |
| Anthropic-compatible | `POST /anthropic/v1/messages` | `message_start` / `content_block_delta` / `message_delta` / `message_stop`, or one `message` body when `stream` is false |

### Reading conversations from Gungnir

Gungnir's server sends its bearer token and the signed-in user's stable ID in `X-Huginn-User`, just as it does for `POST /v1/chat`. Both read endpoints require these headers. The server is responsible for authenticating the user before asserting the ID.

| Request | Response |
| --- | --- |
| `GET /v1/conversations` | `conversations` lists threads with visible messages, most recently active first. Each item has the original `conversation` ID, the last turn's `agent` and `last_message_at`, and a `preview` of up to 120 characters. |
| `GET /v1/conversations/{conversation}` | `conversation` and `turns` for the ID from the chat stream's `opened` event or the list. Each turn includes its ID, agent, timestamp and ordered user/assistant parts. |

Both endpoints accept `limit` (default 20, maximum 100). Pass the returned `next_cursor` back as `cursor` to load the next page. A null cursor marks the end. History starts with the most recent page, ordered oldest to newest within that page so the client can prepend older pages. URL-encode the conversation ID when building the detail URL.

The read scope is the exact API key and asserted user pair used to write the chat. A missing conversation and one outside that scope both return 404. A reset hides preceding turns. Compaction retains original messages in the Web history and omits internal summaries. Attachment parts carry stored metadata; downloads use the same key and asserted user as the upload or generating turn.

### Pushing a message

`POST /v1/messages` sends `text` to a configured `channel` and `chat`, then returns `201` with a `PushedMessage` receipt (`anchor_id`, `channel`, `chat`, `external_message_id`). Optional `agent` must belong to the API key's `agents`. The payload also accepts `actions`, `blocks`, `urgency`, `sensitive`, and `context`; shared examples are in [`tests/contract/push_messages.json`](tests/contract/push_messages.json).

`POST /v1/interactions` creates an `options` or `ask_user` interaction with `prompt`, `choices` (`label`/`value`), optional `free_text`, `links`, `agent`, account handle, `expires_in_s`, `context`, and `urgency`. Target binding and `Idempotency-Key` work as for `/v1/messages`. `POST /v1/interactions/{id}/respond` accepts a zero-based `{index}` or `{text}`, requires a linked `X-Huginn-User`, locks the buttons and continues the asking agent's conversation. `GET /v1/interactions/{id}?wait=0..30` waits until an answer, expiry, or cancellation; script-created interactions without an agent remain `resolved`. Decision actions sent through `/v1/messages` also create interactions.

Each delivered push and each interaction created here also joins the chat's conversation history, so the next agent turn sees it. The text is recorded as an assistant turn that starts with `[Pushed by <API key name>]`, followed by ` · job=<job>` when `context.job` is a string. A `sensitive` push records only that label. An answer to an interaction that has no `agent`, is not a chat turn and does not belong to a run is recorded as a user turn in the `[Answer to "<prompt>": <answer>]` form. These turns are stored under the agent name `push` unless the request named an `agent`, and `/compact` skips them when it picks the latest agent. If the history cannot be written, the message is still delivered and a warning is logged.


An API key can bind its push target with `messages: {channel: assistant, chat: "123"}`. Requests using that key may omit `channel` and `chat`. An explicit value must match the binding or the request returns `403 FORBIDDEN_TARGET`. An unknown bound channel is a startup configuration error. Keys without a binding must supply both fields; omission returns `422 INVALID_REQUEST` in the validation error format.

Send `Idempotency-Key` (1–128 printable ASCII characters, no spaces) to retry a push safely. PostgreSQL reserves the pair of API key name and idempotency key before sending, so concurrent requests and replicas cannot send the same reservation twice. The SHA-256 fingerprint covers the validated request body with defaults and sorted object keys. An identical request after success returns `200` with the first receipt and sends no new message. A different body returns `422 IDEMPOTENCY_MISMATCH`; a pending reservation returns `409 IDEMPOTENCY_IN_PROGRESS`, meaning delivery is uncertain. Without this header, each request sends a new message.

A clear Telegram 4xx rejection, failure to establish a connection, or local failure before sending releases the reservation for retry. A timeout, connection reset, or failure after some message chunks were sent keeps it pending. Failure to save the receipt after sending also keeps it pending. Delivery failures return `500 UNKNOWN_ERROR`. After any 5xx response, retry once with the same `Idempotency-Key`: `201` means the previous attempt did not send, `200` replays a successful delivery, and `409 IDEMPOTENCY_IN_PROGRESS` means delivery is uncertain. Both pending and sent records are retained for at least 24 hours (from reservation or successful completion, respectively), then removed by the existing sweep. After removal, the same key can send again.

`PATCH /v1/messages/{anchor_id}` replaces any supplied `text`, `blocks`, or `actions`; omitted fields stay as they are. Send `"actions": []` to remove buttons, or `"blocks": []` to remove blocks. Empty requests and explicit `null` fields return `422`. `DELETE /v1/messages/{anchor_id}` deletes the message and cancels its pending interaction. Use the receipt's `anchor_id`: it is globally unique and remains stable when buttons change, whereas Telegram message IDs are only unique within a chat.

`POST /v1/interactions/{id}/cancel` cancels a pending interaction without starting an agent turn. The optional body `{"label": "已處理（自動）"}` sets the closed button label (1–200 characters); the same label is used by default. The button stops accepting answers, including free-text replies. Agent-bound interactions use the same cancellation transition as `/new`. An answered, consumed, or expired interaction returns `409 INTERACTION_REFUSED`; a repeated cancellation succeeds without changing the first label. Replacing decision actions creates a fresh interaction and cancels the old one so stale buttons cannot answer the new choices. The mutation result includes the current `interaction_id`; the original `anchor_id` still addresses the card. Removing actions cancels the pending interaction without creating another, while preserving reply routing to the card's agent and context. `GET /v1/interactions/{id}` returns that interaction's own conversation `anchor_id`, which can differ from the card's after replacement. It is not a card mutation address: save the creation receipt's `anchor_id` for `PATCH` and `DELETE /v1/messages/{anchor_id}`.

Only the creating API key name, with its current channel/chat binding and agent permissions, can cancel, edit, or delete a card. Other keys, changed bindings, unknown IDs, and cards created before ownership tracking return `404 MESSAGE_NOT_FOUND`. Ownership is retained for 30 days from creation, then removed by the same sweep that cleans up idempotency records. After cleanup, older cards return `404 MESSAGE_NOT_FOUND`. Mutations support the same `Idempotency-Key` validation, fingerprinting, retention, and `422 IDEMPOTENCY_MISMATCH` / `409 IDEMPOTENCY_IN_PROGRESS` behavior as pushes. Their keys are scoped to the API key name, operation, and resource ID: the same key can edit two different cards or edit and delete one card independently. A mismatch is detected only within that scope. Failed mutations release their reservation so the same key can retry. A successful replay returns the first mutation result without contacting Telegram; without a key, repeated edits to the current content and repeated deletes also succeed without another Telegram request. Each server process uses a separate four-connection pool for ownership locks, leaving the main pool available for interaction updates. Requests beyond that capacity wait up to 10 seconds, then return `503 MESSAGE_MUTATION_BUSY` with `Retry-After: 1`. Concurrent mutations of the same card still return `409 IDEMPOTENCY_IN_PROGRESS`. Telegram lifecycle calls wait at most 5 seconds per retry. A 429 beyond that wait or after retries are exhausted, a 5xx after retries are exhausted, or a network/timeout failure returns `503 MESSAGE_MUTATION_BUSY` with `Retry-After` (Telegram’s delay when known, otherwise 1 second). These transient failures release the reservation, including failures while closing buttons after a refused delete, so the same key re-executes the mutation. Permanent refusals return `200` with `status: unavailable` and store that receipt. Account for four extra database connections per server process when setting PostgreSQL connection limits. Closing an answered interaction holds its row lock for at most 5 seconds.

All successful mutation requests return `200` with `anchor_id`, `status`, optional `detail`, and optional `interaction_id`. Status is `updated`, `deleted`, `cancelled`, `unchanged`, or `unavailable`. Telegram's "message is not modified" is treated as success, and deleting an already missing Telegram message also succeeds. Telegram can refuse old edits or deletes (including its 48-hour deletion limit), invalid content, or missing access; these return `status: "unavailable"` with an explanation instead of `500`. Cancellation and deletion close the pending interaction even if Telegram cannot update the chat; a later answer is still rejected. If Telegram refuses deletion, Huginn also tries to replace the cancelled interaction's buttons with its closed label and links. A refused edit leaves the previous content and interaction intact. Telegram 429 and 5xx responses use the existing bounded retries. An edited Telegram message must fit its 4,096 UTF-16-unit text limit after rendering. For a push split across Telegram messages, the receipt addresses the final message carrying its buttons.

```sh
curl -X POST "$HUGINN_URL/v1/interactions/$INTERACTION_ID/cancel" \
  -H "Authorization: Bearer $HUGINN_TOKEN" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: pr-42-merged' \
  -d '{"label":"PR merged"}'
# {"anchor_id":"...","status":"cancelled","detail":null,"interaction_id":"..."}

curl -X PATCH "$HUGINN_URL/v1/messages/$ANCHOR_ID" \
  -H "Authorization: Bearer $HUGINN_TOKEN" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: pr-42-summary' \
  -d '{"text":"PR merged.","actions":[],"blocks":[]}'
# {"anchor_id":"...","status":"updated","detail":null,"interaction_id":null}

curl -X DELETE "$HUGINN_URL/v1/messages/$ANCHOR_ID" \
  -H "Authorization: Bearer $HUGINN_TOKEN" -H 'Idempotency-Key: pr-42-delete'
# {"anchor_id":"...","status":"deleted","detail":null,"interaction_id":null}
```

Lifecycle contract examples are in [`tests/contract/message_lifecycle.json`](tests/contract/message_lifecycle.json).

### Reconnecting a native chat stream

Gungnir can send `"resumable": true` in `POST /v1/chat` with its bearer token and `X-Huginn-User`. Save the turn ID from the `X-Huginn-Turn` response header or the `turn` field of the `opened` event. Each event has a numeric SSE `id` starting at 1. Save the ID of the last event applied to the UI.

| Request | Behavior |
| --- | --- |
| `GET /v1/chat/turns/{turn}/events` | Send `Last-Event-ID` to replay events after that ID and follow the running turn. Omit the header to replay from the start. |
| `PUT /v1/chat/turns/{turn}/cancellation` | Stop generation. Readers receive a final `cancelled` event when a running turn is stopped. Repeated requests return 204. |

Use the original bearer token and asserted user for both requests. A foreign or expired turn returns 404. After expiry, reload the saved conversation history. Reconnect with GET after a disconnect.

To retry a `POST /v1/chat` whose response was lost, send an `Idempotency-Key` header (1 to 128 printable ASCII characters, no spaces) with `"resumable": true`. The key is scoped to the API key and asserted user. Repeating the request with the same body returns the same turn, replayed from the first event, and never starts a second model call, even when the retries arrive at the same time or reach another process. A different body under the same key returns 409 `IDEMPOTENCY_CONFLICT`, as does a retry that arrives while the first request is still being prepared for more than 30 seconds. A key sent without `"resumable": true` returns 400. Without the header, posting the message again starts another turn. If preparation exceeds its two-minute reservation, the original request returns 409. Retry with the same key. A request refused before its turn starts, such as a 403 or a busy conversation, releases its key.

Events are stored in Redis, so any process can serve reconnects and cancellation without sticky routing; only the process that started a turn runs the model. The store keeps up to 128 running or retained turns across all processes and rejects new resumable turns with 503 at capacity. A turn that exceeds the 1 MiB replay budget ends with an error event. Redis keeps the events and the idempotency key for five minutes after the turn ends, and for as long as its owner renews them while it runs.

A process that did not start the turn passes cancellation on through Redis. The owner stops the model within a few seconds and readers receive `cancelled`; the request returns 204 once the turn has ended, or after 10 seconds if the owner is still stopping.

Each running turn holds a 6-second lease that its owner renews. If the owner crashes or restarts without finishing, the next reader or cancel request after the lease lapses ends the turn: readers receive an `error` event ("Turn interrupted"), a cancel request receives `cancelled`, and nothing reruns the model. A graceful shutdown ends its turns as interrupted at once. An owner that lost its lease stops and can no longer write, so a stale process cannot add events to a turn someone else ended. The conversation lock follows the same lease and frees itself within 30 seconds of a crash. Post again with a new key to retry an interrupted turn.

### Using the compatible surfaces

Point an existing SDK at the compatible surfaces by base URL: `https://host/openai/v1` for the OpenAI client, `https://host/anthropic` for the Anthropic one.

- Both surfaces read `model` as an agent name when it matches an agent the caller's key may use. A client whose only knob is a model picker chooses an agent this way.
- Any other `model` value is left alone, because the agent's configuration decides which LLM answers and the caller does not.
- Both surfaces ignore the message history a client resends and answer from the transcript this service already keeps.
- The thread is named by `conversation`, or by `user` when a drop-in client has no field for it.
- The native surface's first event reports the id a request was given.
- A turn nobody named a conversation for gets a fresh one.

### Authentication and refusals

Callers authenticate with `Authorization: Bearer <token>` against the `api_keys` config section. A key carries:

- the agents it may reach;
- optionally a default `agent`;
- optionally a `router`, where an LLM picks among the key's agents, with `fallback` when it cannot;
- optionally `tools.deny`, to take tools away from what the agent is configured with.

Every refusal lands before the stream opens, because an SSE response has spent its status line by the time the first frame is out.

| Status | Cause |
| --- | --- |
| `401` | The token is unknown or missing. |
| `403` | The key may not use the agent. |
| `400` | The key pins no agent and cannot route. |
| `409` | The conversation is already answering. |

Huginn allows one question at a time per conversation. A second question is rejected and not queued, because a rejection is what a web client can actually show. A failure after the first frame arrives as a terminal `error` event instead, in each dialect's own idiom.

### Unfinished turns

A turn can answer and still stop short of finishing. This happens when it spends its `turn_timeout`, or every iteration that `max_iterations` allowed. Each limit is set per agent, falls back to `defaults`, and then to 300 seconds and 10 iterations.

Such a turn is not a failure. The answer stands, and the caller is told why it ends where it does. Each surface says so in its own idiom, because only the surface knows how its readers hear it:

| Surface | How it reports an unfinished turn |
| --- | --- |
| Native | Emits an `unfinished` event naming the ending before `done`. A turn the chat stopped ends with `cancelled` instead, and no `done`. |
| Compatible | Carry it on the stop reason they already have (`finish_reason: length`, `stop_reason: max_tokens`). A turn the chat stopped ends with the ordinary `stop` or `end_turn`, so no client asks for the rest. |
| Telegram | Appends a plain sentence inviting the reader to ask for the rest. |

The note is never folded into the transcript. It is written for the reader and is not remembered as the agent's own words.

### Sending files

The native request takes `attachments`. Each attachment is one of:

- `{"blob": "<id>"}`, naming a file uploaded with `POST /v1/blobs`. The upload uses the multipart field `file` and is answered `201` with its `id`, `kind`, `mime` and `size`.
- `{"data": "<base64>", "name": "..."}`, inline, for anything up to 1 MB.

The compatible surfaces read the parts their SDKs already send:

- OpenAI: `image_url` as a `data:` URI, `input_audio` and `file`.
- Anthropic: `image` and `document` blocks with a `base64` source.

Huginn hands these parts to the same pipeline Telegram uses, so a voice note is transcribed and a document read before the turn starts. What a file is comes from its bytes, never from the label on the request.

These refusals also land before the stream opens:

| Status | Cause |
| --- | --- |
| `400` | A link to a remote file. Huginn refuses it and does not fetch it. |
| `415` | An unreadable type. |
| `413` | A file over its kind's limit. |
| `404` | A blob outside the caller’s attachment grants. |

An upload no turn ever uses lapses with the `blobs.retention.generated` period.

### Receiving files

A file a tool produced (an image, a voice note, a document) never travels inside the stream.

- The native surface announces it with an `attachment` event carrying `blob`, `kind`, `mime`, `size`, `name` and a relative `url`. The bytes come from `GET /v1/blobs/{id}` with the same bearer token and asserted user, when supplied.
- Uploads and generated files are granted to the API key and asserted user that requested them. Anything else answers `404`, never `403`, so a guessed id learns nothing.
- The compatible surfaces have no wire shape for a file. There the file arrives as a Markdown link appended to the answer text, because their SDKs would not understand an event.

### Streaming details

- A keepalive comment goes out every 15 seconds so an idle proxy does not close the connection during a long tool call.
- `Cache-Control: no-cache` and `X-Accel-Buffering: no` keep an ingress from buffering the stream back into one late answer.
- By default, a client that hangs up cancels the turn it was reading, so the turn does not keep spending tokens on nobody's behalf.

## Runs for runners

Huginn queues work that runs elsewhere, on machines that hold the agent subscriptions. A runner on such a machine pulls runs over HTTP; Huginn never connects to it.

Each run names its executors in order of preference. An executor is an opaque name, up to 200 characters without spaces; Huginn never reads meaning into it, and the runner decides which harness and account it stands for. A runner claims only runs that list one of its own executors, and there is no implicit fallback. Several runners may list the same executor and share its runs. The `runners` config section gives each runner a token and the executors it may claim for:

```yaml
runners:
  workstation:
    token:
      value_from:
        env: HUGINN_RUNNER_WORKSTATION
    executors:
    - dev-codex
```

A runner token can only claim runs. It cannot chat with an agent or manage runs.

### Who creates and manages runs

Agents, HTTP clients and the CLI all manage runs. Each sees only its own:

| Caller | Sees and cancels | May queue for |
| --- | --- | --- |
| An agent with a `runs` tool | Runs from the conversation it is answering | The tool's `executors` |
| An API key with `runs` | Runs from its conversations; with `X-Huginn-User`, only that user's | The key's `runs.executors` |
| `huginn runs` | Every run | Any executor a runner claims |

Run completion notices show the run kind, then the full output from a new line so its Markdown renders, without a run UUID or truncation. Failure notices show the kind, then the reason on its own line.

Every message a person sends is a run as well. A turn that Huginn answers itself is a `turn` run with `runtime` `api`; a turn of an agent with the `runner` runtime is the runner run it queues. The turn still answers at once, under the chat's lock, so it adds no wait. While it works, the chat's `/cancel`, `GET /v1/runs` and a steer through `POST /v1/runs/{id}/steer` treat it like any other run. In Telegram, steering by reply needs a progress message, and only a runner run posts one. Triggers and callbacks queue `api` runs too, and PostgreSQL `NOTIFY` wakes the worker that answers them. A trigger or callback turn whose worker died counts as a failed try, so one that keeps crashing its worker fails after three. A turn whose process stopped before it ended is failed by the sweep a minute after its timeout. On `/v1/chat`, the `run` event names the turn's run, so a client can steer or cancel it while it works. Huginn deletes the runs of finished chat turns it answered itself after seven days; the chat's messages stay.

An empty `executors` list lets a caller read and cancel but not queue. A key without `runs` gets `403` on every runs request. Huginn refuses a run whose executors no configured runner claims, so a typo fails at once instead of waiting a day to expire.

```yaml
tools:
  runs:
    kind: runs
    executors:
    - dev-claude
    # Defaults: timeout_s 1800, max_attempts 2, notify finish.

api_keys:
  web-frontend:
    runs:
      executors:
      - dev-codex
```

The `runs` tool takes one `action`: `create` (a `kind` and a `prompt`), `list`, `get`, `cancel` or `steer` (an `id` and the new instruction as `prompt`). `get` also shows the run's latest five events, so the agent can say how the work is going while the chat goes on. The tool manages the work beside the chat: `list` leaves out the chat's own turns, and the tool will not get, cancel or steer one. A `kind` uses `a-z`, `0-9` and `._:-`, and `turn` is kept for chat turns, for the tool, schedules and HTTP alike. Each run records what its chat hears when it ends: `failure` (the default for HTTP and the CLI), `finish` (the default for agents, which also reports success) or `none`. With `finish`, a run that succeeded also sends the chat the files its runner made, after the message. A file too large for the channel arrives as its `/v1/blobs/{id}` path instead.

### Managing runs over HTTP

API keys send `Authorization: Bearer` as for chat.

| Request | What it does |
| --- | --- |
| `POST /v1/runs` | Queues a run: `kind`, `executors`, and optionally `payload`, `timeout_s`, `max_attempts`, `priority`, `not_before`, `expires_after_s` (default a day; `null` waits forever), `conversation`, `notify`, `session`, `claim_timeout_s` (default 45) and `inputs` (up to 20 blob ids this caller uploaded with `POST /v1/blobs`). Answers `201` with `Location`. |
| `GET /v1/runs` | Lists runs newest first as `{"runs": [...], "next_cursor": ...}`. Filters: `status` (repeatable), `kind`. Pages with `limit` and the opaque `cursor` from the last page's `next_cursor`. |
| `GET /v1/runs/{id}` | `{"run": ..., "attempts": [...]}`. `?wait=30` holds the answer until the run ends or the seconds pass. |
| `PUT /v1/runs/{id}/cancellation` | Cancels the run. Repeating it is safe; a run that already succeeded or failed answers `409`. A run Huginn answers itself stops its turn within two seconds. A chat turn then ends as cancelled: `/v1/chat` readers get `cancelled` and Telegram says "Stopped as asked." A trigger or callback turn posts nothing. |
| `POST /v1/runs/{id}/steer` | `{"text": "..."}` gives a queued or running run a new instruction without starting another run. Answers `201` with the steer's `id`; a run that already ended answers `409`. A run Huginn answers itself, such as one a trigger or callback queued, takes its steers before its next model call; a steer that arrives while it writes its answer gets one more model call to apply it. A steer the run ended before taking is listed under `unapplied` in `GET /v1/runs/{id}` and by the `runs` tool's `get`, so an accepted steer is always either applied or reported. The steer records who gave it: the linked account behind `X-Huginn-User`, or in Telegram the person who replied. |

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
- A `rate_limited` failure rests its executor for `retry_after` seconds (5 minutes when absent) in Redis under `huginn:executor:cooldown:<executor>`. While it rests, no run is handed to it, and it no longer holds back the executors after it, so its run goes straight to the next one. Only `rate_limited` rests an executor; any other failure says nothing about the account. A rate-limited attempt still counts toward `max_attempts`, and a run that has none left fails with the time the executor comes back.
- A claimed run lists its `inputs` (`blob`, `mime`, `size`, `name`). An attempt reads only its own run's files: any other blob, and every request after the attempt ended, answers `404` or `409`. A file the run makes is granted to the run and to the conversation that queued it, and adds an `attachment` event to the run's stream. Huginn keeps no separate file store for runners.
- Each attempt numbers its events from 1. Huginn drops any `seq` it already has, so a runner that lost an answer sends the same events again. Huginn sets `executor` and `attempt` on every event itself, so readers always see where the work actually ran.
- The client that queued a run reads its events like a chat turn, at `GET /v1/chat/turns/run-<run id>/events` with the same `X-Huginn-User`, and resumes with `Last-Event-ID`. Every claim adds an `attempt` event naming the executor and runner; a retry adds `retry`, and the run's end adds `done`, `error` or `cancelled`, however it ends: by its runner, by the sweep, or by a cancel before any runner took it. The stream opens when the run is created, so its creator can follow it before any runner claims it. It stays open for as long as the run has not ended, however long it waits for its next attempt, and carries on from the same event ids. The run's ending is final: nothing is added after it, and the stream ends only as the run does. Cancel a run with `PUT /v1/runs/{id}/cancellation`; the chat turn route answers `400` for a run's stream. Huginn keeps a run's events in Redis for an hour after they stop. Nobody else can read them, and an attempt that ended can no longer add to them.
- Huginn repeats a steer on every renewal until the runner lists it in `consumed`, so a lost answer loses nothing. The runner injects each steer once by its `id` into the running harness session, then acknowledges it on the next renewal.
- An attempt that ended answers `409` to its token. A cancelled run tells its runner through the lease, and finishes when that attempt ends.
- The agent running a run calls back through the worker MCP server at `/v1/worker/mcp`, with the attempt token as its bearer token. `notify_user` sends a message to the chat the run came from.
- A run that an agent queued with its `runs` tool, or a turn of an agent with the `runner` runtime, also gets that agent's MCP tools, under the servers' own tool names, and its built-in `reply_segment`, `present_options`, `ask_user`, `react`, `schedules`, `runs` and `create_callback` tools, under the names the agent gives them. Huginn builds them exactly as in chat, applying `params`, `allow`, `inject` and `bind`, so the remote agent reads and writes the same Muninn scope, replies in the same chat and cannot pick another; injected parameters stay hidden from it. Other built-in tools such as `fetch` and `browser` stay with Huginn's own turns, since a runner has its own network and shell. When the agent has no `schedules` tool, the run still manages the origin chat's schedules through Huginn's own. Huginn lists those tools once a minute per origin, so a burst of calls does not list every server each time. Runs from the CLI or the HTTP API get only `notify_user`.
- How many runs a runner holds at once is the runner's choice; Huginn hands out one per claim.

### Agents that run on a runner

An agent answers with Huginn's own model and tools, the `default` runtime, unless its `runtime` says `runner`. Then it answers every turn through a runner:

```yaml
agents:
  dev:
    description: Works in the repositories on the runner machine.
    instructions: You are dev, working for the person in this chat.
    turn_timeout: 900
    runtime:
      kind: runner
      executors:
      - dev-codex
      - dev-claude
      claim_timeout: 45
    # Answer with Huginn's own model when no runner can; leave it out for work
    # that needs the runner's workspace.
    fallback:
      kind: api
      provider: bifrost
      model: claude-sonnet-5
```

- Each turn queues a `turn` run over the agent's `executors`, in order, with one attempt per executor, and waits for it up to the agent's `turn_timeout`. The chat's lock keeps one turn per chat running at a time. A turn that runs out of time cancels its run and says the answer is unfinished; a failed run's `error` becomes the reply.
- A turn no runner claims within `claim_timeout` per executor plus 15 seconds expires, so the person learns that no runner is serving the executors instead of waiting out the whole `turn_timeout`. The window bounds only the wait for a claim: a run handed on after a rate limit or a lost runner gets a fresh window per executor, so each executor still in line has its turn before the run expires.
- When every executor is resting after a rate limit, or no runner claimed the turn, an agent with an `api` or `default` `fallback` answers the turn with Huginn's own model and says so first. Without one, the reply says no runner can take it and, when known, when the first executor is back.
- A turn that a later executor answered ends with `(answered on <executor>)`, because that is a different harness or account.
- In Telegram, each attempt of an agent's run, a turn or one its `runs` tool or a schedule queued, posts a silent progress message once a runner claims it. The message names the executor and, from the second attempt on, the attempt number. Replying to it while the run is still going steers the run, the same as `POST /v1/runs/{id}/steer`, its Cancel button cancels that run, and `/cancel` cancels every queued or running run of the chat; `/cancel <run id>` cancels only that run, and anything else after `/cancel` cancels nothing. A slow Telegram holds the claiming runner for at most five seconds; past that the run goes on without its progress message. All three act at once instead of waiting behind the busy turn. The button needs Telegram to send button presses: run `huginn telegram set-webhook` again after upgrading, since v0.11.0 registers `callback_query` updates as well as `message`. A cancelled turn ends with "Stopped as asked." and does not fall back to the API. A reply sent after the run has ended starts an ordinary turn. Anyone in the chat can steer or cancel its runs.
- The payload is `{"prompt": ..., "instructions": ..., "session": ..., "sessions": {...}}`. `sessions` maps each executor to the session its latest run in the chat's workspace reported, since one harness cannot resume another's session; `session` is the first executor's. Huginn fills both in when a runner claims the turn, after the chat's previous turn ended, so turns sent back to back resume one session in order. The prompt joins the turn's message texts, with a voice note as its transcript and any other file as its one-line description. The files themselves are the run's `inputs`.
- Telegram starts its typing status before attachment downloads, compaction or routing. The status refreshes while the turn is being prepared and answered. A failed turn replies with a failure note.
- `present_options(prompt, choices, links?, expires_in_s?)` sends quick replies; `ask_user(question, choices?, free_text=true, expires_in_s?)` asks for an answer. Both return immediately. Do not repeat their content, or content sent by `reply_segment`, in the final reply; an empty final reply is fine. `reply_segment` accepts link and copy buttons; use `present_options` for decisions. Interactions expire after 24 hours by default (at most 7 days). Only the linked account whose turn asked may answer; the first answer wins. Telegram buttons lock after a successful answer. A numbered or case-insensitive label reply also answers; replying to an `ask_user` message accepts free text when enabled. With a Decision Model router, other messages may map to a choice or free-text answer using the router's confidence and margin thresholds; unrelated messages and model failures stay ordinary turns. Legacy decision buttons retain their text-reply behavior. `/new` cancels pending interactions, and another `ask_user` from the same agent replaces its previous question in that chat.
- To let a worker request approval, add a tool with `kind: propose_action` and include its name in the agent's `tools`. Only background workers running on behalf of a linked account can see it. `propose_action(prompt, payload)` shows the prompt and the full JSON object in the originating chat. Everyone in that chat can read it, so keep secrets out of both fields. The prompt can contain up to 1,000 characters and the combined JSON must fit in 3,500 UTF-8 bytes. Only the linked account can select Approve or Reject using the buttons. The worker receives an interaction ID. Either decision resumes the session. The decision alone grants no authority to execute the action. Huginn keeps approval tokens out of model prompts.
- The runner answers with `output` `{"text": ..., "session": ...}`. `text` is the reply. The latest `session` any turn of the chat reported is handed back as the next turn's `session`, so the runner can resume the same harness session. A failed or cancelled turn may report its `session` too, because the session holds what that turn began. A new chat, or one cleared with `/new`, starts with `session` `null`.
- The agent's `skills` and `model` are not used, but the model must still resolve, because config validation applies to every agent. Its `mcp` entries and its chat and run tools are lent to the run through the worker MCP server.

### Recurring schedules

Add a tool with `kind: schedules` and add its name to the agent's tools (see `huginn.example.yaml`). Leave `executors` empty to let the agent schedule its own native turns, or list runner executors to also schedule runner runs. In Telegram, for example, ask “Run my morning briefing every weekday at 08:00 Asia/Taipei.” The agent uses `0 8 * * 1-5` and the IANA timezone `Asia/Taipei`.

- Omit `executor` to run a native agent turn in Huginn (which works for both `default` and `runner` agent runtimes) and deliver the reply to the original conversation. Like any turn, it holds the chat until it answers, and a scheduled turn the chat stops posts nothing; schedule long work with an `executor`, so the chat stays free while it runs.
- Pass an allowed `executor` (and `kind`) to queue a runner run carrying the originating `origin_scope`, so the run inherits the agent's scoped MCP tools and memory.
- The tool can create, list, replace or delete schedules in the current conversation. Updates take the full definition and recompute `next_run`. Deletion stops future runs.
- Apply the database migrations before starting the service. Huginn stores schedules in PostgreSQL and checks for due work every 15 seconds, coordinated across replicas by Redis. Missed runs older than the 5-minute grace window are skipped rather than re-run, and the schedule advances to its next future occurrence.

### Event triggers

Declare named webhook triggers under `triggers` (see `huginn.example.yaml`). Each GitHub trigger exposes `POST /notify/github/{name}`, verifies `X-Hub-Signature-256` against its configured secret, deduplicates by `(trigger_name, X-GitHub-Delivery)`, and stores the delivery in PostgreSQL.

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

- The `docker` check builds the image on every push and pull request and runs its entrypoints, without pushing. This surfaces a broken layer as early as any other check. It builds for the runner's architecture only, so an arm64-only breakage shows up when a release publishes.
- Only a release tag pushes to the registry. `main` publishes nothing.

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

A release is a signed tag on `main`. Pushing the tag is the whole procedure, and there is nothing to click afterwards. `pyproject.toml` holds the version of record. CI refuses to publish a tag that disagrees with it or that points off `main`, so the bump and the tag travel together. Tag a commit whose checks have passed; the release does not run them again. The release checks the tag, pushes the image, and only then creates the GitHub release, so a failed publish leaves no release without an image. `python3 tools/release/verify.py vX.Y.Z` checks the tag against the version locally:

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
| `latest` | Floating | Follows the newest release, the same as `ghcr.io/progamesigner/muninn:latest`. |

Tag naming rules:

- The leading `v` is stripped, so `v1.2.3` publishes `1.2.3` and not `v1.2.3`. That part matches how `progamesigner/muninn` names its release images. The floating tags are huginn's own, and muninn publishes neither.
- `vX.Y.Z` and the pre-releases `vX.Y.Z-alpha.N`, `vX.Y.Z-beta.N` and `vX.Y.Z-rc.N` are the only accepted spellings. A tag CI cannot read that way fails and does not publish. Build metadata (`+...`) is not accepted.
- A pre-release tag matches `pyproject.toml` however PEP 440 spells the same version, so `v0.12.0-rc.1` matches `0.12.0rc1` and `0.12.0-rc.1` alike. Other labels are refused because PEP 440 has no spelling for them.
- A pre-release is marked as one on GitHub and never becomes the latest release. Its image gets only its own tag, such as `0.12.0-rc.1`, and leaves `X.Y`, `X` and `latest` where they are.

Publishing a release does not deploy it. The manifests repository pins an explicit tag through kustomize `newTag`, so a rollout is a separate, deliberate change there. That change should pin an immutable `X.Y.Z` and not a floating `X.Y` or `X`, so that a pinned deployment cannot drift underneath itself.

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
- `PATCH /v1/identity`: `{"display_name":"New Display Name"}`.

### Redemption rules

- Claim and link requests reject extra fields, so recipients cannot change the invite's target or memory mode.
- Account creation, external identity, memory binding, and invite consumption commit together.
- Repeated successful redemption by the same external identity is safe. Another identity cannot reuse the code.
- Expected registration failures leave an audit record without gaining memory access.
- Handles use `[a-z0-9._-]{1,64}`, excluding `.` and `..`. Migration refuses incompatible existing handles before altering the schema.

### Asserted users on the chat surfaces

- All three chat surfaces honor `X-Huginn-User`.
- Asserted users get separate conversation namespaces within the application. Compatible `user` still names the conversation when `conversation` is absent.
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

`app/exts/telegram` plus `app/features/channels/telegram` is the working example. A payment callback belongs in the same shape: one `POST /notify/{vendor}` route, a registry mapping vendor kind to config model, and a per-vendor slice beneath it.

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
4. A single set of exception handlers is the only place that turns an exception into the `{code, error, message, request_id}` envelope.
   - The handlers are wired through `RouterManager`'s `exception_handlers` constructor argument.
   - Request validation failures add `details` naming where and what was wrong, never the input that arrived. Nothing else carries details.

Until `ty` narrows a generic class inside `match`, test `isinstance(result, Err)` or `isinstance(result, Ok)` first and read the other case on the fall-through, where the type arguments survive.

## License

The source code and documentation for Huginn are licensed under the [Apache License 2.0](LICENSE). Third-party materials retain their own licenses.

Copyright (c) 2026 Yang Sheng Han
