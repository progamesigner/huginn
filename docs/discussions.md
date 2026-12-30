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

By default, a round gives each participant one turn in order. By default a group can use
two to eight agents and one to four rounds. After the last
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
in the same discussion. Each uses its own instructions and model. By default, group
speakers have no tools or runner sessions. An operator can explicitly grant
[group capabilities](group-capabilities.md). The original
request determines who can speak and how often. Model replies cannot add
participants or extend the discussion.

## Let speakers choose when to contribute

Set `defaults.discussion.autonomous` to `true` to enable this for discussions on
both channels. Direct questions and requests for everyone to answer keep their
usual behavior. Each speaker gets one opportunity per round. A speaker can
propose a change, invite a participant who has yet to speak this round, pass,
or endorse the latest public contribution. Invitations use the participant's
position in the roster. They cannot add someone to the group.

The author supports their own proposal. A new contribution replaces it and
clears the earlier votes. A correction from the user also clears the votes.
Only unanimous support moves the discussion straight to the first speaker's
summary. A pass never counts as agreement. When the round limit is reached
without agreement, the first speaker still summarizes the open questions.

For example, A proposes a plan and asks C to go next. C revises it, B agrees,
then A agrees at the start of the next round. Readers see the proposal, the
revision and the summary. The two votes cost speaker calls but stay out of
the public history.

## Configuring limits

Set the following values under `defaults` in `huginn.yaml`. These built-in
defaults apply to both Telegram and HTTP.

```yaml
defaults:
  discussion:
    autonomous: false
    min_agents: 2
    max_agents: 8
    min_rounds: 1
    max_rounds: 4
```

Use integers for the four limits. A discussion needs at least two agents and one round. Each
maximum must be at least its minimum. Raise `max_agents` to 12 and
`max_rounds` to 6 to allow twelve agents and six rounds.

The agent range applies to the bots sharing a Telegram group and to the
participants selected for a multi-agent HTTP request. You can still address
one agent directly. If you omit Telegram's `discussion_rounds` or HTTP's
`rounds`, Huginn uses `min_rounds`. Asking everyone to reply once always
uses one turn per agent, even when `min_rounds` is higher.

## Limits and stops

The shortest turn timeout among participants applies to the entire discussion.
Each native model call requests at most 4,096 output tokens with provider retries off.
The maximum number of speaker turns is `max_agents × max_rounds + 1`, including
the summary (33 by default). Tools can require additional model calls within
a turn. Runner work has its own executor costs. A worker that takes over before
the first public reply can repeat a model call. Huginn disables replay before
starting a discussion with external capabilities. These limits do not bound
the total price.

Use `/cancel` in the Telegram topic or cancel the requesting member's run
through the [HTTP run endpoints](runs.md#managing-runs-over-http).
Huginn checks for cancellation before each model call and after each response.

## History and delivery

Huginn commits each public contribution and its outgoing delivery before
calling the next speaker. Readers can follow the conversation event feed
while the discussion continues. A message can reach Telegram later than it
appears in the API. Each send has its own delivery receipt.

Only the last message marks the run complete. If a later speaker fails or a
user cancels, earlier replies stay visible. A replacement worker fails an
interrupted discussion that already published a reply instead of repeating
it. If the final answer was saved, the worker can finish without regenerating
it. See [delivery receipts](conversations.md#what-delivery-promises).
