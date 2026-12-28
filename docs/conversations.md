# Conversations, delivery and failures

This page says what Huginn stores for a conversation, what it promises about delivering a message, and how a failure reaches the person or service waiting for an answer.

## Conversation history

PostgreSQL stores an append-only event log for each conversation. A chat identifies a channel and external chat ID; a conversation is one segment of that chat's history. A chat can hold several threads side by side, such as the topics of a [Telegram chat](telegram.md#topics). Each thread has its own history and one open segment. Messages outside any topic share the chat's default thread, whose `thread_key` is empty. `/new` closes the current segment of its thread and opens another. Closing a segment preserves its events, and work already bound to it can still finish there.

Messages, service pushes, cards, answers, steers, run results and system notices share the log. A per-conversation `seq` determines their committed order. Pushes replay where they occurred, including pushes received while a turn was running. Event UUIDs and timestamps do not determine replay order. Revisions and retractions append events instead of rewriting earlier bodies.

The model's history is rendered from these events as stateless XML tags using ISO-8601 timestamps in the resolved user time zone (for example `<message at="2026-12-28T10:45:00+08:00"/>`). Private chats omit the user name and assistant replies render as plain text unless another agent answered; group chats include `from` on user messages. The current turn's last input merges the local weekday, IANA time zone, and any notable elapsed gap directly into its opening tag. Service, hook, and trigger text is wrapped in `<external>` tags. System notices use `<system code="..." at="..." .../>`, run results use `<run-result>`, and summaries use `<summary>`. Stored tool-call and tool-result events are excluded from replay. Compaction runs before a model call when needed and records the sequence range covered by its summary.

Runner sessions track the last input sequence consumed by each agent and executor. A resumed session catches up on later events without replaying its own recorded output. Only successful reports replace the saved session. Failed or cancelled runs keep the last successful session and catch up from there on the next turn. When a runner reports that it no longer has the session, Huginn forgets it and starts over from the full history; see [What a runner does](runs.md#what-a-runner-does).

## What delivery promises

An event and its complete outbound delivery plan commit in one PostgreSQL transaction. A channel outbox worker then delivers the plan. External sends cannot roll back a committed event, so the event log is the record of what was said, and each event's delivery receipt says whether it reached the channel.

Telegram shows typing status and sends completed segments. It does not stream character-by-character drafts.

### Outbound messages are sent at most once

Telegram has no idempotency key, so Huginn cannot ask whether an unanswered send arrived. It never resends a message or file whose outcome is unknown. The outcome is unknown when the request timed out, the connection broke after the request left, Telegram answered with a 5xx status, the answer carried no message ID, or the process stopped while the send was in flight. Huginn records such a delivery as `failed`. The message may still have arrived, so a `failed` receipt means "not confirmed", and a duplicate is not possible.

Huginn retries only when it knows nothing was sent or when repeating is harmless:

- A failed connection, a connection-pool timeout and HTTP 429 are retried. The wait doubles from one second up to five minutes, and Telegram's `Retry-After` is honored when it is longer. A delivery fails for good after eight attempts.
- Edits, deletions, reactions and button updates are retried even after an unknown outcome, because repeating them changes nothing.
- Any other refusal from Telegram is permanent and is recorded without a retry.

A text message waits up to 90 seconds for Telegram's answer. Other operations wait 30 seconds. A file waits 60 seconds plus one second for every 128 KiB.

Deliveries to one chat go out in the order of their events. A later delivery waits until every earlier one for that chat has been sent or has failed, including those for other topics.

### Inbound Telegram updates

Huginn remembers each Telegram update ID in Redis for six hours and skips an update it has already seen. This check is best effort: when Redis cannot be reached, Huginn processes the update anyway, so an update that Telegram redelivers during a Redis outage can be answered twice.

One turn runs at a time in a chat, or in each topic of a chat that has [topics](telegram.md#topics). Turns that a [schedule](automation.md#native-turns) starts run beside it. Messages that arrive while a turn is running wait in a Redis mailbox and are answered together in that topic's next turn.

Huginn keeps each Telegram message in Redis until its turn is done. If Huginn stops before that, the restarted process or another replica takes care of the message once the lock on its chat or topic has lapsed, about half a minute later. It answers a message whose turn had not started. For one whose turn had started, it ends the run as failed, cancels the runner run that turn was waiting for, and asks the person to send the message again. If a tool had already run or a runner had started, the notice also says that some actions may already be done. Nobody is told about a message that was already answered, or about an answered question whose turn Huginn will run again by itself.

This works only while Redis keeps its data. If Redis loses it, a message whose turn was interrupted gets neither an answer nor a notice.

### HTTP writes

Event acceptance, the idempotency reservation and the delivery plan share one transaction. A failure before acceptance rolls all three back. A client that retries with the same `Idempotency-Key` gets the original event and run back, with no second event and no second model call. [Idempotency and delivery](http-api.md#idempotency-and-delivery) has the rules.

## How a failure reaches you

| What failed | What the chat or caller sees |
| --- | --- |
| A Telegram turn raised an error | A system notice in the chat: "I could not finish processing this message. Please try again." |
| Huginn stopped while it worked on a Telegram message | A system notice, after about 30 to 60 seconds, that asks the person to send the message again. It says so when some actions may already be done. |
| No turn could carry out an approval within 15 minutes of the press | The card closes, and a system notice asks the person to send the request again. If a tool had already used the approval, there is no notice. |
| A turn ran out of time or steps | A system notice asking the person to continue. |
| A reply requested over HTTP failed | The run ends as `failed` with an `error`, and its stream ends with an `error` frame. No agent message is appended. |
| No runner or model in the agent's `use` chain could answer | A reply that says no runner can take the turn and, when known, when the first executor is back. |
| A scheduled native turn failed for good | A system notice in its topic that names the job, and says so when some actions may already be done. |
| A background run failed | A notice in the originating chat that names the run kind, unless the run was queued with `notify: none`. The run resource holds the error. |
| A file could not be sent | A system notice in the chat. When the file is too large for the channel, the notice gives its `/v1/blobs/{id}` path. |
| A text message could not be delivered | The event's receipt shows `delivery_status: failed`. Nothing is posted to the chat, since the chat is what failed. |
| A topic was deleted before the answer was sent | The same `failed` receipt. The answer isn't posted elsewhere in the chat. |
| An MCP server is unreachable | `/readyz` still answers 200 and names the server in its `mcp` field. |

A service that pushes messages should read the receipt after writing, because HTTP acceptance does not mean Telegram delivery. `GET /v1/events/{id}` returns the current receipt.

Notices are stored as `author: system` events with a `code` and scalar `params`, separate from agent text. Telegram sends them silently with a localized prefix such as `[系統]` or `[System]`. HTTP clients receive structured notices and render them for their users.

## Language and time zones

System notices, command replies, card labels and Telegram menus support `zh-TW`, `zh-CN`, `en`, `ja` and `ko`.

A linked account's locale takes precedence over the sender's Telegram `language_code`, then `defaults.locale`, then `en`. Telegram Traditional Chinese tags (`zh-Hant`, `zh-TW`, `zh-HK`, `zh-MO`) select `zh-TW`; other Chinese tags select `zh-CN`. An unsupported Telegram language selects English. Time zones resolve from the linked account, then `defaults.time_zone`, then `UTC`.

```yaml
defaults:
  locale: zh-TW
  time_zone: Asia/Taipei
```

In a private Telegram chat, a linked user can send `/language zh-TW` or `/timezone Asia/Taipei`. With no argument, either command reports the current setting. An argument changes the account preference across its linked identities. Time zones must be IANA names. `PATCH /v1/identity` also accepts `locale` and `time_zone`; null clears that preference so resolution uses the defaults again.

The recipient's locale and time zone are resolved when a notice is enqueued. Its rendered delivery plan stays fixed during retries. Changing a preference affects later notices, without rewriting historical events or pending plans. Telegram menus refresh on interaction using the account's locale; group members can have different menus.
