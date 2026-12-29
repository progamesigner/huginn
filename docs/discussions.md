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
