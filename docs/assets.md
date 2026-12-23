# Skills, commands, subagents and the brief

Assets are the skills, commands, subagents, and collaboration brief that an agent loads from a named library. Use this page when you want an agent to pick up those files from a memory service (over MCP) or from a directory on disk.

## Asset sources

Declare named libraries in `assets.sources`. Enable kinds with an agent's `assets` list; select a library and other settings in the corresponding per-kind block.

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

### Selecting a source

- An omitted source means `default`, never the first available library.
- `assets` defaults to an empty list. List any subset of `skills`, `commands`,
  `subagents`, and `brief`, without duplicates.
- The first three selectors (`skills`, `commands`, `subagents`) default to `allow: []`.
- Once a selector is enabled, an empty allowlist offers all valid assets in that selected source and scope. A nonempty list narrows it.

### Source kinds

| Kind | Fields | Notes |
| --- | --- | --- |
| `mcp` | `server`, `list_tool` (default `list_memory_notes`), `read_tool` (default `read_memory_note`), `globs`, `inject`, and `bind` | Default globs are `Agents/skills/**/SKILL.md`, `Agents/commands/*.md`, and `Agents/agents/*/PROMPT.md`. |
| `filesystem` | `root` and `globs` | Neither glob traversal nor symlink escapes are allowed. |

Rules for MCP sources:

- Binding resolves trusted turn identity, including the account's approved `memory_scope`. It does not assume that the display handle names an existing memory vault.
- Missing binding values withhold the library.
- Shared scopes require explicit injection.

Config interpolation and `value_from` work as elsewhere in the configuration.

### Caching and refresh

- Discovery caches are keyed by source, kind, and the complete resolved binding. They have a 15-minute TTL and a bounded entry count.
- Concurrent refreshes share a read. Cancelling the last reader reclaims that work.
- Bodies and the fixed `Agents/AGENTS.md` path are read each time they are used.
- The public asset service's `invalidate(source)` permits controlled refresh. Inventory changes appear on the next interaction after refresh or expiry.
- Permission checks are repeated independently of inventory and menu caches.
- Config changes still require a restart.

### Migrating from `skills.sources`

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
- Migrate the deployed config the same way before enabling commands, subagents or the brief.

## Personal commands and Telegram menus

A personal command is a prompt template that a user stores in their own asset source and runs as a slash command. Enable `commands` on an agent when you want users to call their own templates from Telegram or over HTTP.

### Command files

A command is `Agents/commands/<name>.md`. Its frontmatter has a required `description` and an optional `name` and `agent`. The prompt is the body.

- Only `$ARGUMENTS` is replaced, verbatim. Without it, arguments are appended after the body.
- Built-in names are reserved.
- A template's agent must be authorized and use the same resolved source and scope as that template.
- Ambiguous names across sources are rejected.

### Dispatch

- Telegram dispatch, personal `/help`, and menu discovery use one scoped resolver.
- Template commands enter the normal turn pipeline. They are also available to HTTP callers with a trusted asserted identity.
- Leading-slash text that names no command available to the sender remains ordinary input. Telegram still answers an unknown command itself.
- Mixed identity batches cannot borrow another sender's personal command.
- The original command remains attached to the expanded prompt for provenance. Template text cannot authorize a brief update.

### Telegram menus

- Private menus use chat scope. Group menus use chat-member scope.
- Menus are recomputed on interaction, including after in-chat linking, and after inventory refresh.
- An external unlink or permission change is enforced at the next interaction. Menus never grant access.
- Telegram menu syntax and capacity can omit items. Those items remain available through `/help` and runtime authorization.
- Disabling commands withdraws a menu this process published at the next interaction. Menus published before a restart stay until commands are enabled again.

### Menu synchronization details

- Menus are synchronized in the background only when an authorized agent enables commands, so a slow identity, inventory or Telegram call never delays the conversation.
- Publishing is serialized per bot, chat and member. While one run waits its turn, further requests for that menu are absorbed by it.
- Publishing deduplicates identical content and removes stale entries after a failed replacement.
- Publishing retries at most 3 times per interaction with backoff, and stops 30 seconds after the run starts.
- A failed sync remains eligible for retry.
- Shutdown waits briefly for running synchronizations, then cancels them.
- Restarting rebuilds these caches.

## Constrained subagents

A subagent is a child agent that the parent agent calls as a tool to handle one task. Enable `subagents` when an agent should hand work to a narrower prompt while staying inside the parent's limits.

### Defining a subagent

`agent(name, task)` loads `Agents/agents/<name>/PROMPT.md`. That file has a required `description`, optional `model` and `tools`, and the instructions in the body.

- Additional descriptive metadata is retained by the asset layer.
- Execution limits, provider and MCP settings cannot come from vault frontmatter.
- `subagents.definitions.<name>` may instead define `description`, `instructions`, optional `model`, `tools`, `max_iterations`, `max_completion_tokens`, and `turn_timeout`.
- Config wins a name collision. The collision is logged as a warning when that scope's subagents are listed; the request itself does not fail.

### Delegation rules

- List `subagents` in `assets` to discover vault definitions. Inline
  `subagents.definitions` also permit delegation when `subagents` is absent from the list.
- The default concurrency is 1. `max_concurrency` accepts positive integers.
- Every call shares the parent's semaphore, cancellation, and monotonic deadline, and reserves at least one parent iteration to collect the answer. Queueing and prompt reads spend that budget.
- Delegation uses its reserved deadline instead of the ordinary `tool_timeout`. Other tools keep their configured timeout.
- An external MCP tool is treated as delegation only when listed in that reference's `delegate`, which must be a subset of its `allow`. Such tools are never inherited by children.

### What a child can and cannot do

- Children cannot delegate, update the brief, exceed parent iterations or output limits, or select another provider.
- Requested child tools must be a subset of those available to the parent.
- Children receive their task and instructions. They do not receive parent history, attachments, conversation document grants, or a separate stored conversation.
- Only completed final text returns to the parent. Intermediate drafts do not stream to the reader.
- Files a child produces are delivered with the parent's answer.
- Ordinary inherited tools can still have side effects.

### Limits and logging

- Logs identify the parent turn and child execution without logging task or instruction text.
- There is no aggregate token or spending cap across children.
- The current streaming contract does not expose model token-usage counters.

## Collaboration brief

The collaboration brief is a short shared note, `Agents/AGENTS.md`, that the agent reads at the start of every turn. Enable it when the agent should carry recent agreements with the user from one conversation to the next.

The brief contains recent agreements, summaries and links. Current task progress belongs elsewhere, such as Muninn's per-scope `HEARTBEAT.md`. Detailed decisions and durable knowledge remain in their canonical notes.

### Reading the brief

- Listing `brief` in `assets` reads the selected scope's `Agents/AGENTS.md` afresh each turn.
- The brief is disabled until listed in `assets`. `brief.writable` defaults to `false`,
  `brief.source` defaults to `default`, and `brief.writers` defaults to an empty list.
  `brief.writable` requires `brief` in `assets`; a config that sets only `writable` is rejected.
- The brief follows the static system prompt's cache breakpoint. It does not modify that static prefix.
- A missing brief is acceptable.

### Letting the agent update the brief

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

### Who may ask for a change

Who may ask for a change depends on the source binding.

| Source binding | Brief ownership | Whose request counts |
| --- | --- | --- |
| Binds a personal value (`account`, `actor`, `handle` or `memory_scope`) | The brief belongs to the sender. | Only the sender's own request. |
| Any other binding | The brief is shared. | The brief stays read-only unless `brief.writers` lists the handles whose requests may change it. |

### Write requirements

- Writes need a memory server with versioned, compare-and-set writes. Huginn looks at the server's tool list each turn and uses `write_memory_note` when it accepts `path`, `expected_version` and `expected_absent`. Otherwise it uses an `update_agents_file` tool that accepts `expected_version` and `expected_absent`. [Muninn](https://github.com/progamesigner/muninn) provides the first.
- Existing reads must return a `version` when requested with `include_version: true`. Huginn negotiates this field through the read tool schema and preserves structured MCP metadata and error codes.
- Updates replace the entire file. Conflicts preserve it.
- The client rejects more than 200 lines or 65,536 UTF-8 bytes without truncation.
- The client audits success or failure against the originating message.
- When the server has neither tool, or a read returns no version, the brief stays read-only for that turn and the agent is told that updates are unavailable.

### Measurement

- The brief's byte/character count is logged without its content.
- Prefix stability is tested with fake models.
- Actual cached-token hits and incremental token cost require a later measurement against the selected provider. No paid model calls are part of ordinary tests.

### Integration test

The integration test uses a locally built Muninn binary, independent loopback servers sharing a disposable vault, and a scripted model (no provider calls):

```sh
MUNINN_TEST_BINARY=/absolute/path/to/muninn/target/debug/muninn \
  uv run pytest tests/integration/app/features/briefs/test_muninn_brief.py -q
```

- Without that variable the test skips. It never falls back to a remote server.
- The test clears the server environment.
- It checks creation, next-turn reads, approved memory bindings, read-only enforcement, managed-path protection, and conflicting updates/initial creations across independent servers.
