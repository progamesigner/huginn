# Upgrading

Huginn does not keep old spellings working. A config key or HTTP route that a release removes is gone in that release, and this page says what replaces it. Two things make an upgrade safe to rehearse:

- The config loader rejects a removed key with a message that names its replacement, and `huginn config validate` runs the same loader. Validate the config with the new version before deploying it.
- Database changes are Alembic migrations. Apply them with the new version's code before starting it: `alembic upgrade default@head`.

## From v0.24.0

Upgrade to v0.24.0 first if you run anything older.

Run `alembic upgrade default@head` before rolling out the new workers. It drops
`message_push.outbox_migration`, which v0.22.0 and older still read. v0.23.0 and
v0.24.0 workers can keep running. To go back to v0.22.0, first run
`alembic downgrade 5e6f7a8b9c24` with the new version, which adds the empty column
again.

Huginn no longer takes over work that v0.19.0 or older left unfinished: messages waiting in
Redis, turns still being answered and queued trigger turns. Let v0.24.0 finish it before
you upgrade.

## From v0.23.0 to v0.24.0

If your `huginn.yaml` has no `version`, add `version: 2` at the top before upgrading. v0.23.0 already accepts it.

## From v0.22.0 to v0.23.0

Before upgrading, run this read-only query. Each count should be zero.

```sql
SELECT
    (SELECT count(*) FROM identity_invite
     WHERE kind NOT IN ('link', 'register_new', 'register_existing')) AS invalid_invites,
    (SELECT count(*) FROM trigger_schedule
     WHERE kind COLLATE "C" !~ '^[a-z0-9._:-]{1,64}$'
        OR max_attempts <= 0) AS invalid_schedules,
    (SELECT count(*) FROM agent_run
     WHERE attempt_count < 0 OR max_attempts <= 0) AS invalid_runs;
```

If any count is nonzero, investigate the affected rows before deploying.
The migration rolls back on a CHECK violation and leaves those rows unchanged.

Before deploying, back up `legacy_conversation_turn`, `legacy_conversation_part`,
`legacy_conversation_session`, `legacy_conversation_anchor`, `legacy_message_owner`
and `conversation_event_store_meta`. Revision `5e6f7a8b9c24` permanently deletes
these tables and removes the downgrade guards. Check that the events and
attachments you need are present before proceeding. If you need time to
verify the copies, stop at `alembic upgrade 4d5e6f7a8b23`. Alembic cannot
downgrade past the deletion. Recovery requires the backup.

Run `alembic upgrade default@head` before rolling out the new workers.
The database keeps `message_push.outbox_migration` because v0.22.0 still reads
it. The new workers no longer map it.

v0.22.0 workers can keep running during the upgrade. Index builds and table
checks can briefly block writes. Alembic now waits up to five seconds for
each lock. If it times out, retry once the conflicting transaction ends.

Existing pushes use their last `updated_at` as an estimate of `created_at`.
New pushes record their creation time. Runner state changes now update
`agent_run.updated_at`. To roll back, restart v0.22.0 with the upgraded schema.

## From v0.21.0 to v0.22.0

Existing settings need no changes. Before starting v0.22.0, run
`alembic upgrade default@head` with the new version. The migration adds only
the `trigger_decision` table for [decision triggers](automation.md#decision-triggers).

### Rolling back to v0.21.0

Remove any `kind: decision` triggers before starting v0.21.0. You can leave
the table in place. Running `alembic downgrade f8091a2b3c18` with v0.22.0
drops the table and deletes all saved decisions.

## From v0.20.1 to v0.21.0

Existing bots and HTTP clients can keep their settings. To enable groups, choose
[Telegram enrollment](telegram.md) or [HTTP groups](http-api.md#http-groups).
Review who can read the shared history before connecting the two.

1. Pause incoming traffic. Let workers finish accepted turns and drain pending deliveries.
2. Stop the old workers and back up the database. Validate the config with v0.21.0.
3. Run `alembic upgrade default@head` with v0.21.0. The migrations add HTTP membership, agent rosters and Telegram enrollment records.
4. Start the new workers and resume traffic. Check a private conversation before enabling shared groups.

### Rolling back to v0.20.1

Drain and stop v0.21.0 first. Save a fresh backup. Running
`alembic downgrade c5d6e7f80915` with v0.21.0 drops group membership, agent
rosters and Telegram verification records. Remove group settings before
starting v0.20.1. Upgrading again cannot recover the dropped records.

## From v0.20.0 to v0.20.1

Speech conversion now uses `opusenc` from `opus-tools` instead of ffmpeg with libopus. Local installs that use Gemini speech or OpenAI Realtime speech must install `opus-tools` and put `opusenc` on `PATH` before restarting Huginn. On Debian or Ubuntu, run `apt-get install opus-tools`; on macOS, run `brew install opus-tools`. Having ffmpeg alone no longer satisfies the startup check. The Docker image includes the new dependency. No config change or database migration is needed for this replacement.

## From v0.19.0 to v0.20.0

A cancelled or lost turn can no longer write to its chat or start new work; [Runs](runs.md) has the rules. The config stays as it is, and the database needs a migration.

- Let older workers finish outstanding card answers before switching versions. The new worker queue does not import answers waiting for the old retry sweep. If an answer was left behind, ask the person to send the request again.
- `/cancel` used to stop only runs. It now also closes the sender's tasks behind them, pauses the recurring schedule that started them and revokes their callback URLs. [Stopping work](runs.md#stopping-work) has the details. Tell the people who use your bot.
- `/resume` is a built-in command. A [personal command](assets.md#personal-commands-and-telegram-menus) with that name no longer runs, so rename it. Run `huginn telegram set-my-commands` to show `/resume` in the bot's default menu.
- A schedule over HTTP has a `status`, and `next_run_at` is null while it is paused. Clients that treat a schedule without a next run as finished should read `status`.
- A cancelled runner run used to keep its workspace for as long as its runner renewed the lease. It now has at most 90 seconds to report. A runner that needs longer to stop loses that report.
- When a worker stops renewing a chat turn's lease, another worker can take over the queued turn once the lease expires. It may recover a saved answer or retry the work. HTTP clients should wait for a terminal status. Lease expiry alone does not tell you when the run will finish.
- If you omit `executors` on the `runs` tool, the tool now allows Huginn as well as all configured runners and defaults to `huginn`. To keep jobs on runners, list the allowed runners in order of preference. The first becomes the default. An empty list blocks job creation. See [Runs](runs.md).
- Migration `b4c5d6e7f814` adds `claim`, `parent_claim` and a trigger to `agent_run`. Migration `c5d6e7f80915` adds `agent_run.topic_key`, two indexes and the `turn_input` table. Existing rows keep their claim numbers and start with a null topic key. A shared delivery gets its key when the worker claims it. The existing `trigger_schedule` table already supports `paused`. Run both migrations with the new image.

  ```sh
  alembic upgrade default@head
  ```

- Stop all v0.19.0 processes before starting v0.20.0. An old process can reactivate a paused schedule when an agent edits it. When a v0.20.0 process takes over a scheduled, trigger or callback turn from a v0.19.0 process that is still alive, the old one can still save its answer and call tools, so the chat may get two answers. v0.20.0 only stops its own turns from doing that.
- A chat turn that v0.19.0 is answering keeps the old time limit.

### Rolling back to v0.19.0

Pause new work and schedules. Let v0.20.0 settle outstanding Telegram webhook retries before closing webhook access on every replica. Let requests in flight finish. Keep the [runner endpoints](runs.md#what-a-runner-does) available for claims, lease renewals and results until the workers finish draining work and delivering replies. Never let both versions accept requests at the same time.

Keep the v0.20.0 workers running while they drain the queues. Run both commands in the Redis database Huginn uses. A message can still be waiting for import even when PostgreSQL shows no unfinished turns.

```redis
HLEN telegram:open
HLEN telegram:importing
```

Once both counts reach zero, check PostgreSQL for unfinished API turns and jobs, including cancelled runs that still hold a topic, and HTTP outcomes waiting for publication.

```sql
SELECT count(*) FROM public.agent_run
WHERE runtime_kind = 'api'
  AND ((kind IN ('turn', 'job') AND finished_at IS NULL)
       OR (kind = 'turn' AND created_by LIKE 'http:%'
           AND output -> 'http_pending' IS NOT NULL));
```

When all three counts are zero, close runner access, stop every v0.20.0 process and repeat the checks. If any count is nonzero, a check fails or you cannot confirm that retries and deliveries have settled, stop the rollback. Resume draining with v0.20.0 only. Keep the queues and per-update markers intact.

After the final checks pass, run `alembic downgrade a3b4c5d6e713` with the v0.20.0 image. It checks the SQL condition again before removing turn inputs and claim metadata. It cannot check Redis or pending webhook retries. Once the downgrade succeeds, start v0.19.0 and resume traffic.

Paused schedules stay off if you go back to v0.19.0. To restart one there, edit it with the `schedules` tool.

## From v0.18 to v0.19

Existing requests and configuration keep their defaults. No migration is needed for [per-reply model and effort choices](http-api.md#choosing-a-model-and-effort). A key with reply permission can now select an effort. To allow explicit model selection, add `api_keys.<key>.models`. Review the list for every agent the key can use.

## From v0.18.2 to v0.18.3

The runs of a task now [continue from each other](tasks.md#continuing-the-work). The config and the database stay as they are.

- A run that the `runs` tool queues with a `task` used to get an empty workspace. It now shares the workspace `task:<task id>` with the task's other runs, resumes their session, and waits for the one before it. An agent that wants the runs of a task to work side by side has to ask for `fresh` ones.
- A reply to the progress message of an ended run used to start an ordinary turn. If the run belongs to an open task of the person replying, it now queues the task's next run.
- Runners need no change. Runs that ended before the upgrade had their own workspaces, so the first run of each task after it starts without a session.

Let the task runs queued by v0.18.3 end before you go back to v0.18.2, which would hand them the session of the chat.

## From v0.18.1 to v0.18.2

Each person can now choose when the [digest](tasks.md#the-digest) comes. `tasks.digest` keeps working as the time for everyone who has not chosen one.

- `/digest` is a built-in command. A [personal command](assets.md#personal-commands-and-telegram-menus) with that name no longer runs, so rename it.
- The database needs a migration. It only adds the table `task_digest`, so v0.18.1 can keep running while you apply it and during a rolling update:

  ```sh
  alembic upgrade default@head
  ```

- Run `huginn telegram set-my-commands` to show `/digest` in the bot's default menu.

If you go back to v0.18.1, it ignores the table and uses `tasks.digest` for everyone. To remove the table as well, run `alembic downgrade f2a3b4c5d612` with the v0.18.2 image; this deletes the times people chose.

## From v0.18.0 to v0.18.1

Schedules without an `executor` now run beside the chat instead of holding it, and a restart no longer loses one that has started. [Native turns](automation.md#native-turns) describes the new behavior. The config and the database stay as they are, and both versions can run side by side during a rolling update.

If you go back to v0.18.0, scheduled turns that are still queued wait until v0.18.1 runs again.

## From v0.17 to v0.18

v0.18 adds [tasks](tasks.md). An existing `huginn.yaml` keeps working, and nothing changes for agents until you give them the `tasks` tool. The database needs a migration.

### What changes

- `/waiting` is a built-in command. A [personal command](assets.md#personal-commands-and-telegram-menus) with that name no longer runs, so rename it.
- To use tasks, add a tool with `kind: tasks` to an agent. To get a daily list of what waits, set `tasks.digest`.
- HTTP clients can meet two new things in the event log: cards of the kind `review`, and notices with a `lines` array of further notices. A client that shows notices should show those lines below the first one.

### Upgrade steps

1. Stop every v0.17 process.
2. Back up PostgreSQL.
3. Run the migration with the v0.18.0 image. It adds the tables `task` and `task_event`, and an empty `task_id` column on runs, schedules and interactions. Existing rows keep their values.

   ```sh
   alembic upgrade default@head
   ```

4. Start v0.18.0. Run `huginn telegram set-my-commands` to show `/waiting` in the bot's default menu.

### Roll back to v0.17

Rolling back deletes all tasks. Their schedules are cancelled, because v0.17 would run them without an end, and their open cards are closed.

1. Stop every v0.18 process.
2. Undo the migration with the v0.18.0 image. The v0.17.0 image doesn't know this revision.

   ```sh
   alembic downgrade e1f2a3b4c511
   ```

3. Remove the `tasks` section, and the `tasks` tool with every mention of it, from `huginn.yaml`. v0.17 refuses them.
4. Start v0.17.0.

## From v0.16 to v0.17

Each topic of a Telegram chat is now a conversation of its own. `huginn.yaml` stays the same and there is no database migration.

### What changes

- A message in a [topic](telegram.md#topics) no longer continues the chat's main conversation. That history stays with the messages outside topics, so an existing topic starts empty.
- `/new`, `/compact` and `/cancel` act only on the topic they are sent in.
- A message outside topics keeps its history, its runner session and its workspace.
- An HTTP client that already opened conversations with a `thread_key` gets a workspace for each of them (`conv:<conversation id>`), where they used to share the chat's. On a Telegram channel, messages in such a conversation now go to the topic with that number. They used to go to the main chat. If the key isn't a number, they fail with `ThreadInvalid`.

### Upgrade steps

1. Stop every v0.16 process before starting v0.17. A v0.16 process can't read work that v0.17 started in a topic, and the two would not wait for each other there.
2. Start v0.17.

### Roll back to v0.16

v0.16 can't read schedules and runs made in a topic. One such schedule that comes due stops all others that are due.

1. Choose a moment when no chat turn is running, then stop every v0.17 process.
2. Remove the topic from stored schedules and runs. The schedules then wake in the main chat.

   ```sql
   UPDATE trigger_schedule SET origin_scope = origin_scope - 'thread_key'
   WHERE origin_scope ? 'thread_key';
   UPDATE agent_run SET origin_scope = origin_scope - 'thread_key'
   WHERE origin_scope ? 'thread_key';
   ```

3. Start v0.16. Topic conversations stay in the database, but v0.16 continues the main conversation in every topic and answers outside them. A topic message that v0.17 had not finished is skipped and logged until v0.17 runs again.

## From v0.15 to v0.16

Change the image and the configuration together: v0.15 refuses the new settings.

### Breaking changes

- Set `list_tool`, `read_tool`, `globs` and `brief_path` on every asset source with `kind: mcp`. The built-in defaults are gone, and a source that lacks a setting an agent needs stops the configuration from loading. The error names what is missing.
- Set `globs` and `brief_path` on every `kind: filesystem` source that keeps its files under `Agents/`. The defaults are now `skills/**/SKILL.md`, `commands/*.md`, `agents/*/PROMPT.md` and `AGENTS.md`, directly under `root`. Nothing fails without this change: the files are just no longer found.
- Rename commands, skills and subagents whose frontmatter `name` differs from their file or folder name. They are skipped and logged.
- Raise `assets.max_files` if a library has more than 64 files of one kind. Further files are skipped and logged.
- Expect existing schedules to follow the person who created them. A schedule now uses the library linked to that person's account when it runs, not the one linked when it was made. If the account can't be read, it doesn't run.

A runner can now report `session_lost`. This needs a Skirnir release newer than v0.1.3; older ones work as before.

### Upgrade steps

1. Choose a moment when no chat turn is running, then stop every Huginn process. A turn that v0.15.0 is still working on is lost without a notice.
2. Back up PostgreSQL and `huginn.yaml`.
3. Run the migration with the v0.16.0 image. It only adds the table `config_document`.

   ```sh
   alembic upgrade default@head
   ```

4. Update `huginn.yaml`, check it with `huginn config validate`, and start v0.16.0.

A Muninn source now needs its tools and paths:

```yaml
assets:
  sources:
    default:
      kind: mcp
      server: memory
      bind: {user: memory_scope}
      list_tool: list_memory_notes
      read_tool: read_memory_note
      read_only_tools: [recall_memory_notes, read_memory_notes, read_note_properties]
      globs:
        skill: Agents/@/skills/**/SKILL.md
        command: Agents/@/commands/*.md
        subagent: Agents/@/agents/*/PROMPT.md
      brief_path: Agents/@/AGENTS.md
```

Without `read_only_tools`, those three tools are blocked when a call names the brief, a personal document or a folder above them.

Bind `user` on the source, not on the server: a source can't replace a value that its server sets.

Messages in progress during the upgrade itself are not covered by the notice about interrupted messages.

### Roll back to v0.15

The order matters.

1. Choose a moment when no chat turn is running, then stop every v0.16.0 process.
2. Delete the Redis hash `telegram:open`. v0.15.0 never empties it, and a later upgrade would ask people to resend messages that were answered long ago.

   ```sh
   redis-cli DEL telegram:open
   ```

3. Run the downgrade **with the v0.16.0 image**:

   ```sh
   alembic downgrade d0e1f2a3b410
   ```

4. Restore the old `huginn.yaml` and start v0.15.0.

If v0.15.0 starts before the downgrade, its Alembic reports `Can't locate revision`, and it can't read runs and schedules created for linked accounts. Stop it, run the downgrade with the v0.16.0 image, and start it again.

The downgrade removes the tool limits stored with runs, schedules and callbacks. v0.15.0 runs those without the limits. The command prints how many are affected, so you can cancel them first. It also deletes the stored copies of personal documents.

## From v0.14 to v0.15

No migration, config change or HTTP change is needed. Two behaviors differ from v0.14.0:

- Since v0.14.1 Huginn never resends a Telegram message or file whose outcome is unknown. It records the delivery as failed. v0.14.0 retried once, which could post a duplicate. See [What delivery promises](conversations.md#what-delivery-promises).
- v0.15.0 adds `transport: realtime` for OpenAI speech. OpenAI shuts down `gpt-4o-mini-tts`, `tts-1` and `tts-1-hd` on 2027-01-06, so a `speech` tool on one of those models needs the change described in [OpenAI speech](models.md#openai-speech) before that date.

## From v0.13 to v0.14

v0.14 changes the HTTP contract, configuration and conversation storage. Upgrade the service and its clients together. There are no aliases for removed HTTP routes.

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
- Convert a self-contained config with `huginn config upgrade` (see [Converting a v0.13 config](#converting-a-v013-config)); roots containing `includes` are refused. Do not set `version: 3`: the loader accepts only `1` or `2`.

History and session changes:

- Pushes replay in their actual event order. `/new` starts a new conversation segment. Compaction runs before model calls. Failed or cancelled reports keep the last successful session, with later events supplied on resume.
- Migration backfills events, delivery mappings and successful executor sessions. It renames unused tables to `legacy_conversation_turn`, `legacy_conversation_part`, `legacy_conversation_anchor` and `legacy_message_owner`; `legacy_conversation_session` is also retained. Their data is still present in v0.15. `message_push` remains active for idempotency and receipt caching.

### Operator steps

1. Inventory every HTTP caller, push/card producer, webhook sender and runner. Prepare the request, response, error and SSE changes above before cutover. Keep the v0.13 image, config and runner/client settings for rollback.
2. With the v0.14 CLI, convert a copy of the config using the production environment for validation:

   ```sh
   uv run huginn config upgrade huginn.v0.13.yaml -o huginn.v0.14.yaml --check
   uv run huginn config validate huginn.v0.14.yaml
   ```

   Add `--rename-executors` only when legacy executor names need conversion to `<owning-runner>/<old-name>/default`, and update those names on runner machines and client allowlists at cutover. The converter checks runtime equivalence before writing and refuses ambiguous or behavior-changing conversions. Review the output; YAML comments are lost. Keep credentials and real configs out of the source repository.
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

## Converting a v0.13 config

`huginn config upgrade OLD.yaml -o NEW.yaml` converts a v0.13 config to the current format. Without `-o`, YAML goes to stdout. PyYAML preserves key order but drops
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

Further conversion rules:

- Upgrade consolidates MCP hooks and asset sources that differ only in scalar arguments or injected values, and moves those values into [variables](configuration.md#agent-variables) on their consuming presets or agents. It also moves common child values into their parent preset. For majority values, differing children keep explicit overrides, and the change must reduce the leaf count. Consolidated asset sources receive a shared name. Hoisting repeats until the document stops changing; the equivalence check runs on each pass.
- Upgrade hoists each MCP permission list to the server declaration only when every agent consumer of that server has the same effective value. Agents without a reference gain no tools.
- The old MCP list of `{server: ...}` references and the per-kind asset `enabled` key are removed. The loader names the replacement when it meets one.

The executor migration backfills each existing attempt's position. Downgrading removes model selections. It refuses while any run lists the same executor twice, because the old schema allows each executor once per run; resolve those runs first.

## Earlier renames

- v0.11.0 renamed `/v1/jobs` to `/v1/runs`, the `job` fields of its answers to `run`, the tool kind `jobs` to `runs`, the API key setting `jobs` to `runs`, the `huginn jobs` commands to `huginn runs`, and the errors `INVALID_JOB` and `FORBIDDEN_JOBS` to `INVALID_RUN` and `FORBIDDEN_RUNS` (their codes, 15 and 16, stay). The old names are gone.
- v0.11.0 registers `callback_query` updates as well as `message` with Telegram. After upgrading from an older version, run `huginn telegram set-webhook` again so that button presses arrive.
- `skills.sources` and `skills.source` still load. [Migrating from `skills.sources`](assets.md#migrating-from-skillssources) shows how to move them to `assets.sources`.
- Identity links replaced an older registration flow. [Legacy registration cutover](identities.md#legacy-registration-cutover) has the steps.
