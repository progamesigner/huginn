# Group discussions

A transport can start a discussion for a group that has opted in. Before calling
`run_discussion` in `app.features.agents.discussion`, the transport verifies the
requester's identity and selects the authorized speakers in order. It supplies
the topic and each speaker's permitted context through the `speak` callback.
A reply cannot add speakers or change the limits.

Each round gives one speaker a turn. With speakers A and B and three rounds,
A opens, B sees A's reply, then A sees both replies. Each speaker receives an
immutable tuple of the turns already published in this discussion. The first
turn has round number 1.

## Limits and stops

Supply at least two distinct, nonblank speaker names, positive integers for
`max_rounds` and `max_calls`, and a positive finite `timeout_seconds`.

- Each attempt to call `speak` costs one call, even if it fails. With three
  rounds and two calls, the discussion ends after B with `call_limit`. Finishing
  the last round returns `completed` even if it used the last call. The caller
  must budget any model requests or tools inside a single speaker call separately.
- One deadline covers all speakers, stop checks and publications. Async callbacks
  must yield to the event loop and honor cancellation. A timeout cannot undo an
  external send or force blocking code to terminate.
- The driver awaits `should_stop()` before each speaker and before publishing
  the reply. A stop during generation discards the draft at the next check and
  returns `stopped`. A publication already underway may finish. Cancelling the
  calling task propagates cancellation.

## Checkpoints and failures

The transport awaits its own storage or delivery operation in `publish(turn)`
and raises on failure. Only a successful return adds that turn to the result.
A checkpoint confirms what the callback accepted. See [delivery receipts](conversations.md#what-delivery-promises)
for what reaches the chat.

An empty or whitespace-only reply or a speaker exception ends the discussion
with `speaker_failed`. Exceptions from the control and publication callbacks
return `control_failed` and `publish_failed` respectively. Any `TimeoutError`
returns `timeout`. The transport must report failures to the requester without
exposing callback errors or private text.

The driver keeps no durable state and never retries a failed callback. If a
publication times out, it may already have taken effect. Do not replay it based
on its absence from the returned turns.

## How Huginn runs a group discussion

The first agent proposes an answer, a second agent reviews it and the first
agent responds to the review with a conclusion. Each sees the group's history
and the public text of previous contributions. Each uses its own instructions
and model. Discussion calls have no tools or runner sessions.

The three calls share the shorter of the two agents' turn timeouts. Each call
requests at most 4,096 output tokens and disables provider retries. These
limits apply per attempt. A worker that takes over before the answers commit
may repeat model calls. The limits do not guarantee a maximum price.

Huginn stages the three contributions in memory and commits them in order in
one database transaction. Readers see the batch after the conclusion. Only
the last message marks the run complete. A cancelled or failed attempt cannot
publish a partial discussion. Telegram still delivers each message separately,
so one send can fail after another succeeds.
