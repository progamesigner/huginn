# HTTP API

HTTP clients write events, read conversations, and follow runs. Authenticate with `Authorization: Bearer <token>` from `api_keys`. A trusted application server may add `X-Huginn-User` after authenticating its user. An API key alone writes as a service; the asserted user writes as a user. An active attempt token writes as the agent attached to that run. Clients cannot supply event authors, account IDs, run authorship, or timestamps.

The complete method-and-path inventory is [routes.json](../tests/contract/routes.json). This page covers events, conversations, interactions, files and errors. Other endpoints have their own pages:

| Endpoints | Page |
| --- | --- |
| `/v1/runs`, `/v1/attempts`, `/v1/worker/mcp` | [Runs and runners](runs.md) |
| `/v1/schedules`, `/v1/triggers/{name}`, `/v1/webhooks/{webhook_id}`, `/v1/callbacks/{token}`, `/webhooks/github/{name}` | [Schedules, triggers and callbacks](automation.md) |
| `/v1/tasks`, `/v1/tasks/{id}/cancellation` | [Tasks](tasks.md#tasks-over-http) |
| `/v1/identity` | [Identities](identities.md#registering-over-http) |

Clients moving from the v0.13 routes should read [Upgrading to v0.24.0](https://github.com/progamesigner/huginn/blob/v0.24.0/docs/upgrading.md#from-v013-to-v014).

## API keys

Each entry under `api_keys` has a `token` and the `agents` it may address. `agent` names the default agent; a `router` picks one per message instead. Optional settings narrow the key further: `messages: {channel, chat}` binds it to one external chat, `tools: {deny: [...]}` withholds tools from its turns, and `runs` lets it start replies and manage runs.

```yaml
api_keys:
  web-frontend:
    token: ${HUGINN_KEY_WEB}
    agents: [scout, concierge]
    agent: scout
    runs:
      executors: []
```

A reply is a run, so a key needs a `runs` block before it may send `respond: true`. `executors: []` allows replies and native schedules without letting the key queue work for runners. [Who creates and manages runs](runs.md#who-creates-and-manages-runs) explains the allowlist.

## Targets and access

Telegram sends channel updates to `POST /webhooks/telegram`.

Requests use `target: {channel, chat}`. The public channel `http` selects the caller's own namespace. Each API key and asserted user has a separate namespace. An external channel must be configured and must name a chat. An API key bound with `messages: {channel, chat}` may omit its target; an explicit target must match the binding. Agent and executor allowlists still apply.

A chat can hold several conversations side by side, each under its own `thread_key` of up to 256 characters. `POST /v1/events` takes it in `target`, and `POST /v1/interactions`, `POST /v1/runs` and `POST /v1/conversations` take it at the top level. It is optional, and leaving it out means the chat's default conversation. For a run it needs `conversation` as well. When an event's `target` also has a `conversation_id`, that conversation is used and `thread_key` is ignored.

On a Telegram channel the `thread_key` is the number of a [topic](telegram.md#topics). Huginn accepts a key that isn't a number, but its deliveries fail with `ThreadInvalid`.

A foreign resource UUID and a missing UUID both return 404. Conversation and event reads enforce target binding and agent access. Run reads also enforce run permissions and executor access. Attempt credentials can access only their run's conversation; they cannot create schedules, manage conversation lifecycle, or change service-owned cards.

## Share a verified Telegram group with a web app

Set up a [verified group](telegram.md#verified-groups) first. Give your web server a dedicated key. Bind it to the first bot that joined and the group's negative chat ID. Map each authenticated web user to their numeric Telegram user ID.

```yaml
api_keys:
  garden-web:
    token: ${HUGINN_GROUP_KEY}
    agents: [scout, editor]
    runs: {executors: []}
    messages:
      channel: garden_bot
      chat: '-1001234567890'
      group_members: {reader: 102}
```

On a Telegram channel with `group_owner`, Huginn rejects a key bound to a negative chat ID unless it lists `messages.group_members`. This rule does not apply to private chats or static groups. Even with `runs`, a group key can request replies through `POST /v1/events` but cannot use `/v1/runs`.

Keep the key on the server. Anyone holding it can assert any listed user. For each request, authenticate the person and set `X-Huginn-User: reader`. Telegram user 102 must be allowed and verified on every enrolled bot. The group must meet the configured size limits. A regular key or a chat binding alone cannot open this timeline.

Send `POST /v1/events` with an `Idempotency-Key` and a public text message. For example, to ask for one reply in topic 7, send

```json
{
  "target": {"channel": "garden_bot", "chat": "-1001234567890", "thread_key": "7"},
  "text": "Which plants need shade?",
  "respond": true,
  "agent": "editor"
}
```

Omit `respond` and `agent` to post without requesting a reply. Omit the target for the default thread. A topic number must be a positive decimal integer. If you supply a conversation ID, any topic you also supply must match it. Use `GET /v1/conversations` to find the conversation and `GET /v1/conversations/{id}/agents` to see which enrolled agents the key allows. For group replies use the same `discuss`, `rounds`, `participants` or `reply_all` options as HTTP groups, with an explicit Telegram target. Telegram manages membership and conversation closure.

Both clients use the same conversation, sequence numbers and model history. Huginn queues the web post and the agent's reply for Telegram delivery through the [outbox](conversations.md#what-delivery-promises). Read `GET /v1/conversations/{id}/events` as JSON or SSE. The feed includes earlier public user messages and replies from allowed enrolled agents. Internal events and sensitive messages can leave gaps in the sequence. Membership is checked again on each page, including while following a stream. Losing access does not cancel work already accepted.

Read `GET /v1/events/{id}` to check each message's delivery receipt. On your own web post, `event.content.run_status` reports the requested reply's progress or failure. The key grants access only to the timeline. It cannot read private run details, change earlier messages, send cards or attach files.

## HTTP groups

A trusted web or app server can share one conversation among users of the same unbound API key. Authenticate each person before setting `X-Huginn-User`. Anyone who holds the key can assert any user, so keep the key on the server.

1. As the creator, send `POST /v1/conversations` with `{"group":true,"agents":["scout","editor"]}`. Omit the target and thread key. Save the returned `id` and `target` in your app. The ordinary HTTP list stays private to each user.
2. As the creator, send `PUT /v1/conversations/{id}/membership` with `{"user":"reader-42","present":true}`. Use the exact value your server asserts for the new member. This grants immediate access to earlier public messages. Repeat with `false` to remove access. Only the creator can change membership or close the group and the creator cannot be removed.
3. As any member, send `POST /v1/events` with the returned target and public text. To request a reply, include `respond` and an allowed agent as shown below. A key with a default agent can omit `agent` for a single reply.

```json
{
  "target": {"channel": "http-group", "chat": "10000000-0000-4000-8000-000000000001"},
  "text": "Which assumptions should we check?",
  "respond": true,
  "agent": "scout"
}
```

The optional `agents` list limits who can answer. Choose one or more distinct agents that the key allows and that can reply in groups. If you omit `agents`, the group follows the key's current allowlist, just like groups created before this option existed.

Any member can read `GET /v1/conversations/{id}/agents`. It returns the roster in alphabetical order, for example `{"agents":["editor","scout"]}`, and omits agents the key no longer allows. Only the creator can replace the roster on an open group. Send the full list to `PUT /v1/conversations/{id}/agents` in the same format. Changes apply to new requests. Accepted runs keep their original participants.

With `"respond": true`, choose how the group answers. Every selected agent, including the key's default, must be on the current roster.

- **One reply.** Use `agent` as above, or omit it to use the key's default agent.
- **Everyone replies once.** Set `"reply_all": true`. All agents on the roster reply in alphabetical order, with no summary. You can name an `agent` to go first. Otherwise you need neither a default agent nor a router.
- **Discussion.** Set `"discuss": true` and name the first `agent` explicitly. The remaining agents on the roster follow in alphabetical order. To choose a subset or change the order, supply `participants` with the first agent listed first. Each participant has one opportunity per round. [Autonomous discussions](discussions.md#let-speakers-choose-when-to-contribute) can finish early. After the last round, the first agent adds a summary. Set `rounds` within the [configured range](discussions.md#configuring-limits) (1 to 4 by default). Omit it to use the configured minimum.

For example, adding `"discuss": true, "participants": ["scout", "editor"], "rounds": 2` to the request above gives five replies. Scout and editor take turns twice, then scout summarizes.

Choose either `discuss` or `reply_all`. Both use the configured number range for distinct allowed agents (2 to 8 by default) and reject model, effort and token limit overrides. Only discussions accept `participants` and `rounds`. Huginn rejects the whole request if any selected agent is unavailable or ineligible. It saves the selected order, round count and summary choice with the run so another worker can take over.

Group replies require the key's usual run permission and model agents without personal tools, MCP servers, hooks, assets or private runner chains. Discussions and broadcasts can use [explicitly shared capabilities](group-capabilities.md). Each shared runner must be allowed by the key's `runs.executors`. Changes to the selected runners between acceptance and execution cause the run to fail. Groups reject sensitive messages, cards, attachments, actions, blocks and extra context.

Read `GET /v1/conversations/{id}/events` as JSON or SSE. Messages appear in sequence order. Gaps can occur because the feed omits internal events such as summaries and tool results. `author_name` identifies each member by a group-specific alias and each responding agent by name. Only the requesting member can follow or cancel their run through the [run endpoints](runs.md#managing-runs-over-http). Removing a member blocks subsequent reads and posts. It does not recall delivered messages or cancel accepted work.

## Choosing a model and effort

A client can choose how the agent answers one message. Switching models keeps the conversation, identity, instructions and tools. The next message uses the agent's normal settings unless the client sends its choices again.

To let callers select models, list their [model references](models.md#model-references) in `api_keys.<key>.models`. For example, add the following to a key with reply permission.

```yaml
models: [gateway/quick, gateway/vendor/deep]
```

Every agent available to this key can use each listed model, even one outside its `use` chain. Only list providers allowed to receive those conversations. Huginn checks the provider and its model restrictions when it loads the config. Omitting `models` or setting it to `[]` allows no explicit model selection. A caller with reply permission can still choose an effort for the normal chain.

Call `GET /v1/models?agent=scout` with the same API key to populate a picker. The agent is required and must be available to the key. For example, an OpenAI-compatible gateway might return

```json
{
  "data": [
    {"id": "gateway/quick", "efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"]},
    {"id": "gateway/vendor/deep", "efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"]}
  ],
  "defaults": {
    "model": "gateway/quick",
    "effort": "medium",
    "efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
  }
}
```

Only `data` lists selectable models. For an “Automatic” option, omit `model` and offer `defaults.efforts`, the levels common to the entire chain. The list is empty if a runner can take the turn. `defaults.model` names the first model or is null for a runner first. The adapter determines the listed levels. An individual model or gateway may still reject one.

Send the selection with `POST /v1/events`.

```json
{
  "target": {"channel": "http", "chat": "design"},
  "text": "Check the assumptions in this proposal.",
  "agent": "scout",
  "respond": true,
  "model": "gateway/vendor/deep",
  "effort": "high"
}
```

- With `model`, only that model may answer. An upstream failure fails the run. Omit `model` for the agent's usual order and fallbacks.
- With `effort`, each call in the agent's loop uses the chosen level, including calls after tools and on fallback. Omitting it inherits [the agent's effort](models.md#agent-reasoning-effort). A null default leaves the decision to the provider. The string `"none"` explicitly requests that level. If a selected model cannot take the inherited level, send a supported level with it.
- Both options require a message with `respond: true`. Routing and configured subagent models keep their settings. When a runner-only agent has no default API model, subagents without their own model inherit the selected one. Workflow commands cannot override these settings. Huginn checks known settings before accepting the event. If the router must first choose an agent or a command starts a workflow, the worker checks the remaining settings before answering. An incompatible choice at that point fails the run.
- A model outside the key's list returns 403. Invalid input or a selection known to be incompatible at submission returns 422. Changing either choice while retrying a write changes the request for idempotency purposes.

Read the requested values in `run.payload` on `GET /v1/runs/{id}`. When a native model completes a reply, the top-level `answering` object gives the provider, model and effort used. A provider default appears as null. The reply event also carries `content.answering`.

## Writing events and starting replies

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

A key without `runs` gets `403 FORBIDDEN_TARGET` for `respond: true`. For `respond: true`, input events, the native run, and its receipt commit together before the response. `run` contains the run UUID and URL. Follow `/v1/runs/{id}/events` for progress. A disconnected HTTP client does not cancel the run; cancellation uses `PUT /v1/runs/{id}/cancellation`. A busy conversation returns 409. `agent`, the API key's default agent or router, tool restrictions, and `max_completion_tokens` apply to the turn.

## Idempotency and delivery

Supply `Idempotency-Key` with 1–128 printable ASCII characters and no spaces when retrying an event write or mutation. Keys are scoped to the credential and operation; mutation keys also include the resource ID. Identical retries return 200 with the original event and run IDs and refreshed delivery state. They neither append another event nor start another model call. A different validated body under the same key returns `422 IDEMPOTENCY_MISMATCH`; an acceptance still in progress returns `409 IDEMPOTENCY_IN_PROGRESS`.

Event acceptance, the idempotency reservation, and the delivery plan share a PostgreSQL transaction. A failure before acceptance rolls them back. Accepted requests retain their receipt even if external delivery fails. Receipt and idempotency records are retained for 24 hours.

The outbox worker retries retryable Telegram and network failures. Permanent refusals record failure without undoing the event or releasing its key. A refused revision retains its new content and interaction state. A pending retraction temporarily prevents further edits; a permanent delivery refusal makes the message editable again. To close buttons after a refused retraction, cancel the interaction explicitly.

## Mutating service-owned content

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

## Conversations and event streams

| Request | Result |
| --- | --- |
| `POST /v1/conversations` | Open a conversation segment for the target and `thread_key`, closing that thread's prior open segment; return 201. |
| `GET` and `PUT` `/v1/conversations/{id}/agents` | Read or replace the [HTTP group](#http-groups) agent roster. |
| `PUT /v1/conversations/{id}/membership` | Add or remove a user in an [HTTP group](#http-groups). |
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

## Interactions

`POST /v1/interactions` creates an `options` or `ask_user` interaction. It accepts `prompt`, choices with `label` and `value`, optional free text, links, agent, recipient account handle, expiry, context, and urgency. Target binding and idempotency apply. `GET /v1/interactions/{id}?wait=0..30` can wait for an answer, expiry, or cancellation.

`PUT /v1/interactions/{id}/answer` accepts a zero-based `{index}` or `{text}` and requires a linked `X-Huginn-User` authorized for that recipient. Repeating the same terminal answer succeeds without continuing the agent again; a conflicting terminal answer returns 409. Huginn saves the answer and queues the agent’s turn in one transaction. An answer submitted here without an agent stays in the conversation without starting a turn.

`PUT /v1/interactions/{id}/cancellation` closes an owned pending interaction without starting a turn. An optional `{label}` sets the button label; otherwise a localized handled label is used. Repeated cancellation preserves the first label. Answered, consumed, or expired interactions return `409 INTERACTION_REFUSED`. Cancellation returns an `EventReceipt`, and button delivery may remain pending after the interaction is closed.

## Schedules

`GET` and `POST /v1/schedules`, plus `PATCH` and `DELETE /v1/schedules/{id}`, manage scheduled turns and runner jobs. See [Schedules over HTTP](automation.md#schedules-over-http).

## Files

Upload with `POST /v1/blobs`, using multipart field `file`. The 201 response includes `id`, `kind`, `mime`, `size`, and name. Add up to 10 attachments to an event as `{blob: "<id>"}` or inline `{data: "<base64>", name: "..."}`. Files are typed from their bytes. Voice notes are transcribed and documents read before a responding turn starts. Remote URLs are refused without fetching them.

Generated files are announced in run `attachment` frames with metadata and a relative `/v1/blobs/{id}` URL. Fetch the bytes using the same API key and asserted user. Missing, expired, or ungranted blobs all return 404. A failed grant emits an `attachment_unavailable` notice instead of a link. Unused uploads expire according to `blobs.retention.generated`.

## Errors

Every HTTP error uses `application/problem+json` with `type`, `title`, `status`, `detail`, `instance`, numeric `code`, named `error`, and nullable `request_id`. Validation problems also include field locations, messages, and error types. Sensitive input is excluded. Common refusals are 401 for invalid credentials, 403 for explicit ACL violations, 404 for hidden resources, 409 for busy/conflicting operations, 422 for invalid input, 413 for oversized files, and 415 for unsupported file types.
