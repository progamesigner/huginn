# Runs and runners

Huginn queues work that runs elsewhere, on machines that hold the agent subscriptions. A runner on such a machine pulls runs over HTTP; Huginn never connects to it.

Each run names its executors in order of preference. Names use `runner/harness/account`,
for example `workstation/codex/main`, with at least three nonempty segments and at most
200 characters without spaces. The first segment names a configured runner; that runner
alone may claim the executor. Further segments belong to the runner's harness and account
selection. The `runners` section declares each runner's token:

```yaml
runners:
  workstation:
    token:
      value_from:
        env: HUGINN_RUNNER_WORKSTATION
```

A runner token can only claim runs. It cannot chat with an agent or manage runs.

## Who creates and manages runs

Agents, HTTP clients and the CLI all manage runs. Each sees only its own:

| Caller | Sees and cancels | May queue for |
| --- | --- | --- |
| An agent with a `runs` tool | Runs from the conversation it is answering | The tool's `executors` |
| An API key with `runs` | Runs from its conversations; with `X-Huginn-User`, only that user's | The key's `runs.executors` |
| `huginn runs` | Every run | Any executor a runner claims |

Localized run completion notices show the run kind and, when present, `output.summary` or `output.text` in a separate paragraph. Failure notices identify the run kind; read the run resource for its error details.

Each chat turn has a run. Several waiting Telegram messages can share one turn. Huginn queues chat turns by chat or topic. A turn that Huginn answers itself is a `turn` run with `runtime` `api`. If an agent's `use` chain delegates the work, Huginn queues a runner run. While the turn is running, `/cancel` in the same topic, `GET /v1/runs` and a steer through `POST /v1/runs/{id}/steers` treat it like any other run. In Telegram, steering by reply needs a progress message, and only a runner run posts one.

Triggers and callbacks queue `api` runs too, and PostgreSQL `NOTIFY` wakes the worker that answers them. A schedule without an `executor` queues an `api` run as well, and [Native turns](automation.md#native-turns) says how it is retried. A trigger or callback turn whose worker died counts as a failed try, so one that keeps crashing its worker fails after three.

A worker renews its 30-second lease while it answers a chat turn. If the lease expires, another worker can take over a Telegram or HTTP turn, a card answer or a turn reporting a runner result. It can recover a saved answer or retry the work. If a runner has begun the answer, the new worker waits for that run and uses its answer, within that run's own time limit. It never goes back to earlier entries of the agent's `use` chain, and tries later ones only if a rate limit ended that run. If a tool may already have acted, or the runner's run failed for another reason, Huginn avoids repeating that work and reports the failure when it has no answer to recover. A turn fails when it needs a fourth worker. Lease expiry alone does not mean that a turn has failed.

For HTTP replies, the event receipt names the run so a client can steer or cancel it while it works. Huginn deletes the runs of finished chat and scheduled turns it answered itself after seven days. If a turn issued callback URLs, Huginn keeps the run until those URLs expire or are revoked. The chat's messages stay.

Cancelling a turn that Huginn answers itself works as follows:

- The turn is told at once through `NOTIFY`, or within two seconds if that notification is lost. It gets five seconds to tidy up. After that its chat or topic is free again, even if a tool ignores the cancellation and never returns, so the next message waits about seven seconds at most.
- Once the cancellation is stored, the turn can't start another tool call, save an answer, post a card, create a run, schedule or callback, or create or change a task. The same holds for a scheduled, trigger or callback turn that another worker has taken over, and for a turn that works inside such a turn: a trigger's turn with a session per delivery, or one delegated to a runner. Every run has a number for this, `agent_run.claim`, which a database trigger raises whenever a worker takes the run. When Huginn itself answers the run, it also adds a random amount. A crash of PostgreSQL can undo a claim that was not on disk yet, and counting by one would give the next worker the same number, so both could answer. Huginn refuses calls and answers that name any other number than the current one. After a takeover, the old worker cannot take unread steers or hand them to a runner. A runner working on the answer of a chat turn goes on for the new worker, and its calls to Huginn and its cards keep working. A runner working inside any other turn that was taken over gets `cancelled: true` when it tries to renew its lease.
- A tool call that had already begun is not undone, and may still finish outside Huginn. Its result is kept only if it comes before the run ends.

An agent can use the `runs` tool to start a background job with `executor: huginn`.
The same agent works in a separate session, even when the job belongs to a task.
No runner is required. With the default `notify: finish`, the answer or a failure
notice returns to the original topic. Use `failure` for failures only or `none`
for neither. Cancelling a job sends no additional result.

Omit `executors` on the `runs` tool to allow Huginn and all configured runners.
The tool defaults to `huginn` in that case. A nonempty list allows only the
listed executors and defaults to the first. An empty list blocks creation.
Huginn tries a local job up to three times unless you set `max_attempts`.

The `huginn` choice applies only to the `runs` tool. For API keys and schedules,
omitting `executors` permits every configured runner. An empty list blocks runner
work but still permits native schedules. A key without `runs` gets `403` on every
runs request. Huginn rejects executor names whose runner is not configured.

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

The `runs` tool takes one `action`: `create` (a `kind` and a `prompt`), `list`, `get`, `cancel` or `steer` (an `id` and the new instruction as `prompt`). `get` also shows the run's latest five events, so the agent can say how the work is going while the chat goes on. The tool manages the work beside the chat: `list` leaves out the chat's own turns, and the tool will not get, cancel or steer one. `create` also takes the id of an open [task](tasks.md) as `task`. A runner working on the task [continues the last run](tasks.md#continuing-the-work) unless it asks for a `fresh` start. A `kind` uses `a-z`, `0-9` and `._:-`, and `turn` is kept for chat turns, for the tool, schedules and HTTP alike. Each run records what its chat hears when it ends: `failure` (the default for HTTP and the CLI), `finish` (the default for agents, which also reports success) or `none`. With `finish`, Huginn records the successful result and queues the agent’s turn or saves a notice in one transaction. It publishes files separately after that commit. A file can arrive before the reply. If Huginn stops before publishing a file, replaying the result will not send the missing file. A file too large for the channel arrives as its `/v1/blobs/{id}` path instead.

## Stopping work

`/cancel` ends work without asking a model. In one transaction, Huginn stores all of this together with the reply that lists it:

- The topic's unfinished runs are cancelled, with the unfinished runs they started, whichever topic those are in. `/cancel <id>` starts from one run or task of the chat instead of the topic.
- The [tasks](tasks.md#stopping-a-task) those runs work for are closed, which ends their schedules and open cards.
- A recurring schedule without a task that started one of those runs is [paused](automation.md#paused-schedules).
- The callback URLs that those runs, and all earlier runs of the closed tasks, handed out stop working.

A crash therefore leaves either everything or nothing stopped. Work that was being added at that moment is stopped too or refused.

Anyone in the chat can stop its runs. Tasks and schedules are closed or paused only if they belong to the sender or to nobody; the reply says when one of someone else goes on.

What a stop cannot do:

- **Undo an action.** A tool call that had begun may still take effect. When the stopped turn ends, a second message names the calls whose outcome Huginn doesn't know, so that somebody can check them. A webhook or callback turn does not send this message yet.
- **End a runner's process at once.** The runner hears of it when it next renews its lease. Its calls to Huginn are refused before that, but its own shell keeps running until then. The reply says when a runner was already at work, because Huginn can't see what it did.
- **Revoke an old URL.** Callback URLs made before v0.20.0 don't record which run made them. Such a URL is revoked only when a turn that it started is stopped.

`PUT /v1/runs/{id}/cancellation` and an agent's `runs` tool still cancel only the run itself.

## Managing runs over HTTP

API keys send `Authorization: Bearer` as for [events](http-api.md).

| Request | What it does |
| --- | --- |
| `POST /v1/runs` | Queues a run: `kind`, `executors`, and optionally `payload`, `timeout_s`, `max_attempts`, `priority`, `not_before`, `expires_after_s` (default a day; `null` waits forever), `conversation`, `thread_key`, `notify`, `session`, `claim_timeout_s` (default 45) and `inputs` (up to 20 blob ids this caller uploaded with `POST /v1/blobs`). Answers `201` with `Location`. |
| `GET /v1/runs` | Lists runs newest first as `{"data": [...], "next_cursor": ...}`. Filters: `status` (repeatable), `kind`. Pages with `limit` and the opaque `cursor` from the last page's `next_cursor`. |
| `GET /v1/runs/{id}` | `{"run": ..., "attempts": [...]}`. `?wait=30` holds the answer until the run ends or the seconds pass. |
| `PUT /v1/runs/{id}/cancellation` | Cancels the run. Repeating it is safe; a run that already succeeded or failed answers `409`. A run Huginn answers itself stops its turn within two seconds. A chat turn then ends as cancelled: `/v1/runs/{id}/events` readers get `cancelled` and Telegram receives a localized cancellation notice. A trigger or callback turn posts nothing. |
| `POST /v1/runs/{id}/steers` | `{"text": "..."}` gives a queued or running run a new instruction without starting another run. Answers `201` with the steer's `id`; a run that already ended answers `409`. A run Huginn answers itself, such as one a trigger or callback queued, takes its steers before its next model call; a steer that arrives while it writes its answer gets one more model call to apply it. A steer the run ended before taking is listed under `unapplied` in `GET /v1/runs/{id}` and by the `runs` tool's `get`, so an accepted steer is always either applied or reported. The steer records who gave it: the linked account behind `X-Huginn-User`, or in Telegram the person who replied. |

- `Idempotency-Key` on `POST /v1/runs` makes a retry return the first run with `200`. The same key with a different kind, executors or payload answers `409`. Keys are scoped to the caller.
- `conversation` ties an HTTP run to one of the key's chat conversations, so the agents answering there can see and cancel it. `thread_key` picks one [topic](telegram.md#topics) or thread of that chat.
- A run another caller cannot see answers `404`, not `403`.
- Every run carries a `workspace_key` for the runner to pick a worktree, directory or container by. `session` `shared` (the default) gives every run of one chat the key `conv:<chat id>`, which stays the same across `/new`. In a topic or another thread the key is `conv:<conversation id>`, so each topic has a workspace of its own and `/new` starts a fresh one. `isolated`, or a run with no `conversation`, gets its own `run:<run id>`. Runs that a schedule queues are always isolated, and so are those the `runs` tool queues without a task, so a long background run never holds up its chat's next turn. The runs that continue a task share the key `task:<task id>` and never one with the chat. A run keeps its key across attempts. Runners claim one run per key at a time: the next run of that chat or topic waits in the queue until the attempt holding its workspace ends, while other keys go on. Huginn never touches the runner's files.

## Managing runs from the command line

`huginn runs` reads and writes the database directly, so it needs `HUGINN_DATABASE_URL` and sees every run.

```sh
huginn runs create research -e workstation/codex/main --prompt task.txt --origin support_bot:123456 --notify finish
huginn runs list
huginn runs get <run-id>
huginn runs cancel <run-id>
```

`create` takes the run kind, one or more `-e` executors in order of preference, and either `--prompt` (a file whose text becomes `payload.prompt`) or `--payload` (a JSON object). `--origin channel:chat` names the chat the run belongs to and reports to. `huginn runs create --help` lists the rest: timeout, attempts, priority, start time, expiry and an idempotency key.

## What a runner does

Each claim creates an attempt and answers a token for that attempt only. Every later call for the attempt sends that token as `Authorization: Bearer`.

| Request | What it does |
| --- | --- |
| `POST /v1/attempts` | `{"executors": [...], "wait": 30}` with the runner token. Waits up to `wait` seconds for a run, then answers `201` with `{"attempt": ..., "run": ..., "token": ...}`, or `204`. |
| `PUT /v1/attempts/{id}/lease` | Extends the lease and answers `lease_until`, whether the run was cancelled, and its pending `steers` (`id`, `text`, `created_at`), oldest first. An optional `{"consumed": [steer ids]}` acknowledges the steers the harness took. |
| `POST /v1/attempts/{id}/events` | `{"events": [{"seq": 1, "event": "progress", "data": {"text": "cloning"}}]}` streams progress to the run's readers. `event` is one of `delta`, `progress`, `tool`, `segment`, `reaction` and `attachment`. Answers `{"accepted": <highest seq>}`. |
| `GET /v1/attempts/{id}/blobs/{blob}` | Downloads one of the run's `inputs`, or a file an earlier attempt of the run made, with its name in `X-Filename`. |
| `POST /v1/attempts/{id}/blobs` | Keeps a file the run made: the bytes as the body, its type as `Content-Type`, and optionally a URL-encoded `X-Filename`. Answers `201` with `blob`, `kind`, `mime`, `size`, `name` and the `url` the client that queued the run downloads it from. Files are limited to 20 MiB and kept for `blobs.retention.generated`. |
| `PUT /v1/attempts/{id}/result` | `{"status": "succeeded", "output": {...}}` or `{"status": "failed", "error": "...", "retry_after": 600}`. Add `"reason": "rate_limited"` when the subscription refused the work, or `"reason": "session_lost"` when the harness no longer has the session. Any other reason is refused with 422 and the attempt keeps running. Sending the same result again is safe. With `finish`, an eligible agent explains the result in the chat. Otherwise the notice quotes `output.summary`, or `output.text` when there is no summary. |

- Waiting claims and `?wait` reads wake on a PostgreSQL `NOTIFY`, and check again every 5 seconds in case they missed one.
- A lease lasts 90 seconds and never reaches past the run's `timeout_s`. An attempt that stops renewing is lost, and its run is queued again while attempts remain. Cancelling a run ends the renewals: the runner has what is left of the lease to report. If it doesn't, the sweep ends the run and frees its workspace, at most 105 seconds after the cancellation. Huginn cannot end a process on a runner's machine, so a runner that is cut off may still be working there.
- The times above assume that the clocks of Huginn's servers agree. If the process that held a run had a wrong clock, another one takes the run over up to one lease later. A queued run has no such limit: when a wrong clock wrote its retry time, the run waits until then.
- A run fails for good when it runs past `timeout_s`, when its last attempt is lost, when its runner reports a failure without `retry_after` (or has no attempts left), or when nobody claims it before it expires.
- A background worker can use `ask_user` or `propose_action` once per attempt when the originating chat supports inline buttons and the worker has a linked account. After sending the request, end the turn and report `succeeded` with the harness session ID in `output.session`. Huginn returns `waiting_for_input` for both the attempt and the run. Release the worker slot and keep the workspace. A missing or invalid session ID fails the run.
- Once the linked account answers, the next sweep queues the same run for its original runner and executor. This also works when the answer arrived before the report. The runner resumes the saved session with the answer in `payload.prompt`. The payload includes `interaction_id` and `response`. The new attempt gets a fresh token and does not cost a retry. Cancelling the question cancels the run. An unanswered question that expires fails the run.
- Executors for a new run are tried in the run's order. The first may claim at once; each later one waits one more `claim_timeout_s` while the run stays unclaimed, so a run that names `[a, b]` goes to `b` after 45 seconds if no runner took it for `a`.
- A `rate_limited` failure rests its executor for `retry_after` seconds (5 minutes when absent), using Redis key `huginn:executor:cooldown:<executor>`. By default every model on that executor rests. Add `"scope": "model"` to rest only the attempt's executor/model pair; other models and runs without that model remain eligible. Resting choices do not hold back later executors in the run's preference order. Only `rate_limited` rests a choice; any other failure says nothing about the account. A rate-limited attempt still counts toward `max_attempts`, and a run that has none left fails with the recovery time.
- A `session_lost` failure makes Huginn forget that stored session. If the attempt had not begun, the run goes back to the queue at once: the next attempt gets no session and a prompt with the whole history, and it does not count toward `max_attempts`. This happens once per run. The run fails with the reported error when the attempt had already sent an event or taken a steer, when the session is one the caller chose or one that continues a worker's question, or when a session is lost again. `retry_after` is ignored and the executor does not rest.
- A claimed run lists its `inputs` (`blob`, `mime`, `size`, `name`). An attempt reads only its own run's files: any other blob, and every request after the attempt ended, answers `404` or `409`. A file the run makes is granted to the run and to the conversation that queued it, and adds an `attachment` event to the run's stream. Huginn keeps no separate file store for runners.
- Each attempt numbers its events from 1. Huginn drops any `seq` it already has, so a runner that lost an answer sends the same events again. Huginn sets `executor` and `attempt` on every event itself, so readers always see where the work actually ran.
- The client that queued a run reads `GET /v1/runs/{id}/events` with the same API key and asserted user. JSON and SSE use the same `<epoch>:<seq>` IDs; resume SSE with `Last-Event-ID`. Claims add `attempt` frames, retries add `retry`, and a terminal run ends with `done`, `error`, or `cancelled`. The stream remains readable while the run is queued or running. Cancel with `PUT /v1/runs/{id}/cancellation`. Redis retains finished run streams for an hour; expired history returns `410 STREAM_EXPIRED`. An ended attempt can no longer append frames.
- Huginn repeats a steer on every renewal until the runner lists it in `consumed`, so a lost answer loses nothing. The runner injects each steer once by its `id` into the running harness session, then acknowledges it on the next renewal.
- An attempt that ended answers `409` to its token. A cancelled run tells its runner through the lease, and finishes when that attempt ends. Until then its token can only renew the lease and report the result. The worker MCP server and `/v1/events` answer `401`, and the attempt's events and files answer `403 RUN_CANCELLED`. A runner's tool call that had already begun is not interrupted.
- The agent running a run calls back through the worker MCP server at `/v1/worker/mcp`, with the attempt token as its bearer token. `notify_user` sends a message to the chat the run came from.
- A run that an agent queued with its `runs` tool, or an agent turn delegated through a `use` chain, also gets that agent's MCP tools, under the servers' own tool names, and its built-in `reply_segment`, `present_options`, `ask_user`, `react`, `schedules`, `runs`, `tasks` and `create_callback` tools, under the names the agent gives them. Huginn builds them exactly as in chat, applying `params`, `allow`, `inject` and `bind`, so the remote agent reads and writes the same Muninn scope, replies in the same chat and cannot pick another; injected parameters stay hidden from it. Other built-in tools such as `fetch` and `browser` stay with Huginn's own turns, since a runner has its own network and shell. When the agent has no `schedules` tool, the run still manages the origin chat's schedules through Huginn's own. Huginn lists those tools once a minute per origin, so a burst of calls does not list every server each time. Runs from the CLI or the HTTP API get only `notify_user`.
- How many runs a runner holds at once is the runner's choice; Huginn hands out one per claim.

## Agents that run on a runner

Each agent's `use` chain lists what may answer, in order: API models (`provider/model`),
runner executors (`runner/harness/account`), or single-key executor/model mappings.
The first segment must name an LLM provider or runner; provider and runner names must
be distinct. A `use` string selects a shared profile; an inline list defines the chain
directly. Profiles and inline chains must be non-empty. Omitting `use` selects
`[defaults.model]`, which must then be configured.

Consecutive executor entries share one delegated run. When no runner can take that
run, Huginn tries the next entry. An API entry falls through only on a 429 or 5xx
before streaming starts; an error after output or tool calls began ends the turn.
An exhausted chain says that no runner can take the turn, or asks the person to try again
when the chain names no runner. Subagent definitions take an API `model`, not a chain.

Agent budgets apply to every entry. Compaction and subagents use the first API model
in the chain, or `defaults.model` when the chain contains only executors. Router
candidates come from the channel or API key's `agents` list.

```yaml
version: 2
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

- Each consecutive executor group queues a `turn` run over its entries, in order, with one attempt per executor, and waits for it up to the agent's `turn_timeout`. The lock keeps one turn running at a time in a chat, or in each of its topics; a scheduled turn runs beside it. A turn that runs out of time cancels its run and appends a localized timeout notice. A failed run appends a failure notice; its error details remain in the run resource.
- A turn no runner claims within `claim_timeout` per executor plus 15 seconds expires, so the person learns that no runner is serving the executors instead of waiting out the whole `turn_timeout`. The window bounds only the wait for a claim: a run handed on after a rate limit or a lost runner gets a fresh window per executor, so each executor still in line has its turn before the run expires.
- When every executor is already resting after a rate limit, a rate limit ended the turn's run, or no runner claimed the turn, a following API entry answers the turn with Huginn's own model and says so first. Without another entry, the reply says no runner can take it and, when known, when the first executor is back. If any attempt of the run was lost or failed for another reason (except a `session_lost` that restarted the run), its runner may already have acted, so Huginn reports the failure and no later entry answers.
- The answering model or executor is recorded in the agent event's `body.answering` metadata.
- In Telegram, each attempt of an agent's run, a turn or one its `runs` tool or a schedule queued, posts a silent progress message once a runner claims it. The message names the executor and, from the second attempt on, the attempt number. Replying to it while the run is still going steers the run, the same as `POST /v1/runs/{id}/steers`, its Cancel button stops that run and the task it works for, and `/cancel` [stops the work](#stopping-work) of the topic it is sent in, or of the chat outside its topics. A slow Telegram holds the claiming runner for at most five seconds; past that the run goes on without its progress message. All three act at once instead of waiting behind the busy turn. The button needs Telegram to send button presses, which `huginn telegram set-webhook` registers by default (see [Telegram](telegram.md#register-the-webhook)). A cancelled turn ends with a localized cancellation notice and does not fall back to the API. A reply sent after the run has ended [continues its task](tasks.md#continuing-the-work), or starts an ordinary turn when there is no task to continue. Anyone in the chat can steer or cancel its runs.
- The payload is `{"prompt": ..., "instructions": ..., "session": ..., "sessions": {...}}`. `sessions` maps each executor to its last successful session in the conversation, since one harness cannot resume another's session; `session` is the one of the executor that takes the run. Huginn fills both in when a runner claims the turn, after the previous turn of the chat or topic ended, so turns sent back to back resume one session in order. The prompt joins the turn's message texts, with a voice note as its transcript and any other file as its one-line description. The files themselves are the run's `inputs`.
- Telegram starts its typing status before attachment downloads, compaction or routing. The status refreshes while the turn is being prepared and answered. A failed turn replies with a failure note.
- `present_options(prompt, choices, links?, expires_in_s?)` sends quick replies; `ask_user(question, choices?, free_text=true, expires_in_s?)` asks for an answer. Both return immediately. Do not repeat their content, or content sent by `reply_segment`, in the final reply; an empty final reply is fine. `reply_segment` accepts link and copy buttons; use `present_options` for decisions. Interactions expire after 24 hours by default (at most 7 days). Only the linked account whose turn asked may answer; the first answer wins. Telegram buttons lock after a successful answer. A numbered or case-insensitive label reply also answers; replying to an `ask_user` message accepts free text when enabled. With a Decision Model router, other messages may map to a choice or free-text answer using the router's confidence and margin thresholds; unrelated messages and model failures stay ordinary turns. Legacy decision buttons retain their text-reply behavior. `/new` cancels its topic's pending interactions, and another `ask_user` from the same agent replaces its previous question in that topic.
- To let a worker request approval, add a tool with `kind: propose_action` and include its name in the agent's `tools`. Only background workers running on behalf of a linked account can see it. `propose_action(prompt, payload)` shows the prompt and the full JSON object in the originating chat. Everyone in that chat can read it, so keep secrets out of both fields. The prompt can contain up to 1,000 characters and the combined JSON must fit in 3,500 UTF-8 bytes. Only the linked account can select Approve or Reject using the buttons. The worker receives an interaction ID. Either decision resumes the session. The decision alone grants no authority to execute the action. Huginn keeps approval tokens out of model prompts.
- The runner answers with `output` `{"text": ..., "session": ...}`. `text` is the reply. The last successful session for that agent and executor is handed back on the next turn, with events after its consumed-input cursor. A failed or cancelled report does not replace that session. A new chat, or one cleared with `/new`, starts with `session` `null`.
- During a delegated turn, the agent's `mcp` entries and its chat and run tools are lent to the run through the worker MCP server.

Schedules and webhook triggers that queue runs are covered in [Schedules, triggers and callbacks](automation.md).
