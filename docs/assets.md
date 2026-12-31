# Skills, commands, subagents, workflows and the brief

Assets are the skills, commands, subagents, workflows, and collaboration brief that an agent loads from a named library. Use this page when you want an agent to pick up those files from a memory service (over MCP) or from a directory on disk.

## Asset sources

Declare named libraries in `assets.sources`. Enable kinds with an agent's `assets` list; select a library and other settings in the corresponding per-kind block.

```yaml
version: 2
mcp_servers:
  memory:
    transport: http
    url: https://memory.example/mcp
    inject: {agent: default}
assets:
  max_entries: 256
  sources:
    personal:
      kind: mcp
      server: memory
      bind: {user: memory_scope}
      list_tool: list_memory_notes
      read_tool: read_memory_note
      # A wrong entry here removes the path protection for that tool.
      read_only_tools: &muninn_reads
        - recall_memory_notes
        - read_memory_notes
        - read_note_properties
      globs: &muninn_globs
        skill: Agents/@/skills/**/SKILL.md
        command: Agents/@/commands/*.md
        subagent: Agents/@/agents/*/PROMPT.md
      brief_path: Agents/@/AGENTS.md
    team:
      kind: mcp
      server: memory
      inject: {user: team}
      list_tool: list_memory_notes
      read_tool: read_memory_note
      read_only_tools: *muninn_reads
      globs: *muninn_globs
    local:
      kind: filesystem
      root: /opt/huginn/assets
      # These are the filesystem defaults; omit globs to use them.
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
| `mcp` | `server`, `list_tool`, `read_tool`, `globs`, `brief_path`, `inject`, and `bind` | Works with any MCP server and has no defaults. |
| `filesystem` | `root`, `globs`, and `brief_path` | Default globs are `skills/**/SKILL.md`, `commands/*.md`, and `agents/*/PROMPT.md` under `root`; `brief_path` defaults to `AGENTS.md`. Neither glob traversal nor symlink escapes are allowed. |

The `personal` source above is a complete Muninn source. An `mcp` source has no
defaults, so another server needs its own tool names and paths. A YAML anchor and
alias, as with `muninn_globs`, lets sources share one set of globs.

A source adds to its server's `inject` and `bind` but cannot turn a bound key into a
fixed one. That is why `user` is set on each source above and not on the server.

An `mcp` source needs a setting only for the kinds an agent enables. Config loading
fails and names what is missing.

| Enabled kind | Required on the source |
| --- | --- |
| `skills`, `commands`, `subagents` | `list_tool`, `read_tool`, and that kind's `globs` entry (`skill`, `command`, `subagent`) |
| `brief` | `read_tool`, `brief_path` |

The list tool must accept `glob` (and `cursor` when it pages) and return paths as a
list or as `{items, next_cursor}`. The read tool must accept `path` and return the
text or `{content, version}`.

Rules for MCP sources:

- Binding resolves trusted turn identity, including the account's approved `memory_scope`. It does not assume that the display handle names an existing memory vault.
- Missing binding values withhold the library.
- Shared scopes require explicit injection.

Config interpolation and `value_from` work as elsewhere in the configuration.

### Caching and refresh

- Discovery caches are keyed by source, kind, and the complete resolved binding. They have a 15-minute TTL and a bounded entry count.
- Concurrent refreshes share a read. Cancelling the last reader reclaims that work.
- Bodies and the source's brief path are read each time they are used.
- The public asset service's `invalidate(source)` permits controlled refresh. Inventory changes appear on the next interaction after refresh or expiry.
- Permission checks are repeated independently of inventory and menu caches.
- Config changes still require a restart.

### Limits

`assets` bounds what a library can add to a turn: `max_files` per kind (64),
`max_file_bytes` per file (65536), `max_description` characters per description
or name (300), and `max_descriptions` characters per kind (12000). Files are taken
in path order. A long description is cut; the others are skipped. Both kinds of
skip are logged. Control and format characters are removed from descriptions, and
frontmatter is limited to 16 KiB without YAML aliases.

A frontmatter `name` must match the path: the file name for a command, and the
folder that holds `SKILL.md` or the prompt for a skill or subagent. A file with
another name is skipped, so it cannot replace the real one. A broken or escaping
symlink skips only that path.

### Configuration documents

`AssetSource` in `app/features/assets/sources.py` is the contract for one library.
`MCPAssetSource` and `FilesystemAssetSource` implement it, and both serve the same
inventory rules. Besides assets, a source can serve three named documents:
`permissions`, `hooks`, and `mcp`. [Personal configuration documents](permissions.md#personal-configuration-documents)
describes what they do in a turn.

| Setting | Meaning |
| --- | --- |
| `documents` | Path of each document. A filesystem source defaults to `<name>.json` under `root`; an `mcp` source has no default. A `.json` file holds the object itself, a `.md` note holds exactly one fenced `json` block. |
| `scope_key` | The tool argument that decides whose library an `mcp` source reads (`user` for Muninn). |
| `shared_documents` | Read documents even from a shared library. Default `false`. |
| `read_only_tools` | Further tools of an `mcp` source's server that only read, exempt from the path guard (see [Collaboration brief](#collaboration-brief)). Default empty. |
| `write_tool`, `write_arguments` | The compare-and-set write tool of an `mcp` source and the names of its `path`, `content`, `expected_version` and `expected_absent` arguments. Without them the source is read-only. |

Without `shared_documents`, documents are read only when the library is known to be
the sender's alone: `scope_key` is bound to `account` or `handle`, or to
`memory_scope` or a service binding that the identity store marks exclusive. A
binding made with `--shared`, or one whose exclusivity is unknown, counts as
shared.

Ownership is read when a turn runs, never stored with a schedule or a run. A
scheduled turn, a woken or answered run, a callback and a runner's borrowed tools
all reload the account's handle, `memory_scope` and bindings, so a schedule follows
its creator to a new library and loses one that becomes shared. If the account
cannot be read, that turn does not run and runner tools are refused. A filesystem source has no binding and needs `shared_documents: true`.

```yaml
assets:
  sources:
    personal:
      # server, tools, globs and brief_path as above
      bind: {user: memory_scope}
      scope_key: user
      documents:
        permissions: Agents/@/config/permissions.md
        hooks: Agents/@/config/hooks.md
        mcp: Agents/@/config/mcp.md
      write_tool: write_memory_note
      write_arguments:
        path: path
        content: content
        expected_version: expected_version
        expected_absent: expected_absent
```

`read_config` reads the file every time and answers `absent`, `valid`, `last-valid`
or `unavailable`. An invalid or unreadable document keeps the last valid one for
that source and scope in memory; Huginn also stores that copy in PostgreSQL. `${VAR}` stays literal text, duplicate
keys and non-object roots are invalid, and `max_file_bytes` (64 KiB) bounds the
size. Only a `not_found` tool error or structured status makes an `mcp` document
absent; the document's text is never read as a status. The server must therefore
report a missing file as structured content `{"code": "not_found"}`, with or without
`isError`: the same words in a text block alone count as the document. A filesystem source opens
a document and every folder above it without following symlinks, so a linked or
broken one makes the document unreadable.

### Migrating from `skills.sources`

Muninn keeps private notes under `Agents/@/`; `Agents/<name>/` is a shared channel.
An MCP source no longer has built-in tool names or paths. Spell them out as in the
`personal` source above, in every such entry of `assets.sources`, `skills.sources`
(which takes `glob` instead of `globs`) and `skills.source`, and add `kind: mcp`
where it is missing. Delete old `Agents/skills`, `Agents/commands` or
`Agents/agents` globs. A filesystem source that still uses that layout under its
`root` must now set those globs and `brief_path: Agents/AGENTS.md` explicitly.

When it converts a v0.13 file, `huginn config upgrade` keeps every explicit value.
A filesystem source gets the v0.13 paths spelled out, so it behaves as before. An
MCP source gets Muninn's tools and the private-channel paths where it said nothing.
Those paths differ from v0.13 on purpose, because current Muninn cannot serve the
old ones, and the command prints each moved setting. It also warns about an explicit
setting that still names an old path. It does not rewrite current-format files.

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

A command is `Agents/@/commands/<name>.md` in Muninn, or `commands/<name>.md` under a filesystem root. Its frontmatter has a required `description` and an optional `name` and `agent`. The prompt is the body.

Whoever can write the library could choose the agent, so Huginn ignores a command's
`agent` field and routes as if it had none. Set `command_agent_field: true` on the
source to honour the field.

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

`agent(name, task)` loads `Agents/@/agents/<name>/PROMPT.md` in Muninn, or `agents/<name>/PROMPT.md` under a filesystem root. That file has a required `description`, optional `model` and `tools`, and the instructions in the body.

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
- There is no aggregate token or spending cap across children, except inside a [workflow](#declarative-workflows).

## Declarative workflows

A workflow is a Markdown file that lists steps for subagents to run. Someone starts it by sending `/name`, and Huginn answers once, when the steps have ended. The file is only data: it cannot run code.

Workflows are off until `workflows.agents` lists an agent. That agent needs an API model and at least one source of subagents.

Workflow files live in an asset source, chosen by `workflows.source` (`default` unless set). A `filesystem` source reads `workflows/*.md`. An `mcp` source needs `list_tool`, `read_tool` and `globs.workflow`:

```yaml
assets:
  sources:
    default:
      # kind, server, tools and the other globs as before
      globs:
        workflow: Agents/@/workflows/*.md
workflows:
  agents: [assistant]
```

The source's own `bind` decides whose files a person sees. The file is read again each time someone starts it. A file that cannot be parsed is skipped, and so is one whose `name` differs from its file name.

### Writing a workflow

```markdown
---
description: Research a topic and write a summary
steps:
- id: search
  agent: researcher
  tools: [websearch, fetch]
  task: "Find recent sources about {{input}}"
- id: write
  agent: writer
  needs: [search]
  task: "Write a summary from these findings: {{search}}"
---
Answer in the language of the topic.
```

- `name` is optional and defaults to the file name. The body is guidance placed before every step's task.
- `agent` names a subagent the parent agent may use.
- `tools` lists the tools the step gets. **A step without `tools` gets none**, unlike an ordinary subagent. A tool must be available to the parent, inheritable by children and allowed by the subagent's own `tools`.
- `{{input}}` is the text after the command. `{{step_id}}` is the output of a step listed in `needs`. Placeholders are replaced once, so `{{...}}` inside an output or input stays plain text.
- `inputs` optionally lists required input names. A single name receives the whole text; several names are given as `/name topic=... audience=...`.
- Step outputs reach later steps marked as external content. So does the input when a schedule or trigger started the workflow.

A file may be 64 KiB, its frontmatter 16 KiB, each task 8 KiB and the input 16 KiB. A task may grow to 256 KiB once its placeholders are filled in; a larger one fails its step.

Unknown keys, duplicate ids, missing references, cycles, unknown placeholders and too many steps are refused with the path of the field, such as `steps[1].needs[0]`, before any step runs.

### Starting one

- `/name` follows the same rules as [personal commands](#personal-commands-and-telegram-menus): built-in names win, and a name offered by two different files is withheld.
- Send the command without other messages. Attachments and messages sent while it runs do not reach the steps.
- A native schedule whose prompt is `/name ...` starts the workflow too.
- Steps always use an API model, even when the agent's `use` list starts with an executor.

### Limits

| Setting | Default | Meaning |
| --- | --- | --- |
| `max_steps` | 10 | Steps in one file |
| `max_concurrency` | 3 | Steps running at once; the agent's `subagents.max_concurrency` (default 1) also applies |
| `timeout` | 600 | Seconds for the whole workflow; the agent's `turn_timeout` also applies |
| `max_output_chars` | 20000 | Characters kept from each step and in the answer |
| `max_llm_calls` | 40 | Model calls by all steps together, plus the one that chooses the agent when the channel has a router |
| `max_tool_calls` | 60 | Tool calls by all steps together |
| `max_tokens` | 400000 | Input and output tokens of all steps together |
| `max_completion_tokens` | 16384 | Output tokens of one model call, for agents and subagents that set no limit of their own |
| `source` | `default` | Asset source that holds the workflow files |
| `models` | `[]` | Models, besides the parent's, that a vault subagent may choose in a step |

A workflow file cannot change these settings.

Before each model call, Huginn reserves the estimated input and the largest allowed output, then replaces the reservation with the usage the provider reports. A call that does not fit waits for running calls to finish. If it still does not fit, it gets whatever output is left, or the workflow stops. The total can pass `max_tokens` when the real input is larger than its estimate, which is one token per three bytes. It can also pass it when the router uses `engine: decision`, because decision providers offer no output limit, but then no further model call starts. The same estimate is charged when a provider reports no usage or a call fails.

`max_completion_tokens` exists so that steps can run at the same time. Without it, a call from an agent with no limit of its own would reserve all the remaining tokens, and the other steps would have to wait. A higher value reserves more, so fewer steps fit side by side.

Model calls inside a workflow are not retried by the provider's SDK, and the turn does not compact the conversation history.

### When something goes wrong

- **A step fails:** this includes a model that reports an error or runs into its output limit. Steps that need the result do not run, and independent steps continue. The answer contains the finished outputs that no other finished step used, and a notice lists the steps without a result.
- **Time or budget runs out:** no further step starts, and the finished outputs are returned in the same way.
- **The user stops it:** running steps are cancelled and no partial answer is sent.
- **A step needs approval:** when [tool permissions](permissions.md#tool-permissions) ask before a tool, the person gets a card for that one call and the step fails. After approving, start the workflow again. The approval counts only if the step makes exactly the same call. While the card waits, a tool call by any other step fails that step too. A workflow started with no linked account, for example by a trigger, gets no card and the step fails.
- **Huginn restarts:** the workflow does not resume. Its run is marked failed, and it has to be started again.

A running workflow keeps the definition it started with, even if the file changes. Steps cannot start workflows, schedules, callbacks or other subagents.

## Collaboration brief

The collaboration brief is a short shared note, `Agents/@/AGENTS.md` in Muninn or `AGENTS.md` under a filesystem root, that the agent reads at the start of every turn. Enable it when the agent should carry recent agreements with the user from one conversation to the next.

The brief contains recent agreements, summaries and links. Current task progress belongs elsewhere, such as Muninn's per-scope `HEARTBEAT.md`. Detailed decisions and durable knowledge remain in their canonical notes.

### Reading the brief

- Listing `brief` in `assets` reads the selected scope's brief afresh each turn.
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
- On every MCP server, Muninn memory mutations or property edits targeting `Agents/@/AGENTS.md` or the older `Agents/AGENTS.md` (or moving or deleting `Agents/@` or `Agents`) are blocked. Huginn assumes Muninn's default `Agents` directory.
- Every `brief_path` a source configures is protected on its server and on every server entry with the same host and port, whatever the scheme, path or query. A tool passes only if it is the `read_tool` or `list_tool` of every source on that host, and no source on that host writes with it. Every other tool is blocked from naming a configured brief or document path, any folder above it, or the library root, because its name cannot show whether it takes a whole folder.
- List further tools that only read in a source's `read_only_tools`. They join the exemption under the same rule: every source on that host and port must name the tool as its `list_tool`, its `read_tool` or in `read_only_tools`. For Muninn these are `recall_memory_notes`, `read_memory_notes` and `read_note_properties`; without them, a recall whose `path_prefix` or `query` is exactly a protected folder is blocked. A wrong entry removes the protection for that tool, so list only tools that cannot change anything. Loading refuses the source's `write_tool` and the mutating tools Huginn knows.
- So a second, separate library on the same host cannot write a note at exactly that path through a generic tool. Huginn also cannot tell that two different host names reach one server, and does not protect the path across them.
- Other memory writes remain available.

### Who may ask for a change

Who may ask for a change depends on the source binding.

| Source binding | Brief ownership | Whose request counts |
| --- | --- | --- |
| Binds a personal value (`account`, `actor`, `handle` or `memory_scope`) | The brief belongs to the sender. | Only the sender's own request. |
| Any other binding | The brief is shared. | The brief stays read-only unless `brief.writers` lists the handles whose requests may change it. |

### Write requirements

- Writes need a memory server with versioned, compare-and-set writes. Huginn looks at the server's tool list each turn and uses `write_memory_note` when it accepts `path`, `expected_version` and `expected_absent`. Each write returns the new `version`. For Muninn's own brief path only, Huginn otherwise uses an `update_agents_file` tool of an older service that accepts `expected_version` and `expected_absent`. [Muninn](https://github.com/progamesigner/muninn) provides the first.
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
- Build the binary from Muninn 1.10.2 or later before running it.
