# Group discussions

Choose who should answer in a [shared Telegram group](telegram.md#automatic-discussion)
or an [HTTP group](http-api.md#http-groups). Replies appear in the group's
public history. Addressing one agent keeps the others silent. Everyone in the
group can still read the answer.

| What you want | Telegram | HTTP event with `respond` set to `true` |
| --- | --- | --- |
| One answer | Mention the bot, for example `@GardenBot` | Set `agent` to the chosen agent |
| One answer from each agent | Begin the text with `@all` | Set `reply_all` to `true` |
| Several rounds and a conclusion | Enable `discussion_groups` and set `discussion_rounds` on the first bot | Set `discuss` to `true`, name the first `agent` and set `rounds` |

## How Huginn runs a group discussion

A round gives each participant one turn in order. The group can use two to
eight agents and one to four rounds. The default is one round. After the last
round the first agent summarizes the discussion in one extra turn. Asking
everyone to reply once skips this summary.

For example, three agents A, B and C answer in this order.

| Request | Public replies, in order | Model calls |
| --- | --- | ---: |
| Ask B | B | 1 |
| Ask everyone | A, B, C | 3 |
| Discuss for one round | A, B, C, then A summarizes | 4 |
| Discuss for two rounds | A, B, C, A, B, C, then A summarizes | 7 |

Each speaker sees the group's history and the text of earlier contributions
in the same discussion. Each uses its own instructions and model. The group
discussion and all-agent modes have no tools or runner sessions. The original
request determines who can speak and how often. Model replies cannot add
participants or extend the discussion.

## Limits and stops

The shortest turn timeout among participants applies to the entire discussion.
Each call requests at most 4,096 output tokens and disables provider retries.
Eight speakers over four rounds plus the summary can use up to 33 model calls
per attempt. A worker that takes over before the replies commit may repeat
model calls. The limits do not guarantee a maximum price.

Use `/cancel` in the Telegram topic or cancel the requesting member's run
through the [HTTP run endpoints](runs.md#managing-runs-over-http).
Huginn checks for cancellation before each model call and after each response.

## History and delivery

Huginn holds the replies in memory until all speakers finish. It commits the
messages in order in one database transaction. The conversation event feed
identifies each speaker. Only the last message marks the run complete.
A failed or cancelled attempt cannot publish a partial discussion. An empty
answer also stops the attempt.

Telegram delivers each message separately after the commit. One send can fail
after another succeeds. Cancelling cannot recall messages that have already
been sent. See [delivery receipts](conversations.md#what-delivery-promises).
