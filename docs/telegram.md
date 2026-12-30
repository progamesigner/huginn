# Telegram

Telegram is the chat channel Huginn supports. Each entry under `channels` is one bot. Telegram calls Huginn's webhook for every message, so Huginn must be reachable from the internet over HTTPS.

Outside [verified groups](#verified-groups), access is open by default. Anyone who finds the bot can message it, and an unlinked sender is answered as an isolated anonymous user without personal memory. Keep that in mind when you choose what the bot's agents can do. [Identities](identities.md) covers linking people to accounts.

## Configure the bot

Create a bot with Telegram's BotFather and put its token in the environment. Choose a random `secret_token` as well: Telegram sends it with every webhook call, and Huginn uses it to tell which bot the call is for, so each channel needs a different one.

```yaml
channels:
  support_bot:
    kind: telegram
    token: ${TELEGRAM_BOT_TOKEN}
    secret_token: ${TELEGRAM_WEBHOOK_SECRET}
    webhook_base_url: https://huginn.example.com
    agent: scout
```

A channel answers with exactly one of:

- `agent`: one agent answers everything.
- `router` with an `agents` list: a model picks one of the listed agents for each message, and `router.fallback` (which must be in the list) answers when it cannot decide. The commented block at the end of `huginn.example.yaml` shows the router settings.

Check the file with `huginn config validate` and restart the server.

## Register the webhook

```sh
huginn telegram set-webhook
huginn telegram webhook-info
```

`set-webhook` tells Telegram to deliver `message` and `callback_query` updates to `<webhook_base_url>/webhooks/telegram`. Button presses arrive as `callback_query`, so keep both unless you have a reason to change `--allowed-updates`. Pass a channel name to act on one bot, `--url` to override `webhook_base_url`, and `--drop-pending` to discard the updates Telegram has queued. `webhook-info` shows the registered URL, the number of pending updates and Telegram's last delivery error. `delete-webhook` unregisters the bot.

Huginn answers a webhook call whose secret matches no channel with 403.

`huginn telegram set-my-commands` publishes the built-in commands as the bot's default menu, in the language of `defaults.locale`.

## What people can send

Text, photos, voice messages and supported documents. Voice messages are transcribed when `transcription` is configured.

Built-in commands:

| Command | Effect |
| --- | --- |
| `/start` | Shows how to get started. |
| `/help` | Lists the available commands, including the sender's [personal commands](assets.md#personal-commands-and-telegram-menus). |
| `/new` | Starts a new conversation in this [topic](#topics). Earlier messages leave the model's context. |
| `/compact` | Summarises this topic's conversation to free up context. |
| `/cancel` | Stops this topic's queued and running runs, with the tasks they work for and whatever would start them again. [Stopping work](runs.md#stopping-work) has the details. `/cancel <id>` stops one run or task, whichever topic of the chat it belongs to. |
| `/resume` | Runs the sender's [paused schedules](automation.md#paused-schedules) of this topic again. `/resume <id>` resumes one, whichever topic it belongs to. An invalid ID or one that does not match a paused schedule you can resume leaves all schedules unchanged. |
| `/waiting` | Lists the questions, approvals and [tasks](tasks.md#what-waits-for-the-person) in this chat that need the sender, then the other active tasks. |
| `/digest` | Shows or changes when the sender gets the [daily list of what waits](tasks.md#the-digest), for example `/digest 08:00` or `/digest off`. |
| `/register`, `/iam`, `/identity`, `/invite`, `/displayname` | Manage the sender's account. See [Registering from Telegram](identities.md#registering-from-telegram). |
| `/language`, `/timezone` | Show or change the account's language and time zone. See [Language and time zones](conversations.md#language-and-time-zones). |

While an agent works, Telegram shows the typing status. Replies arrive as completed segments. When a runner does the work, a silent progress message appears; replying to it steers the run and its Cancel button stops it. After the run has ended, a reply can [continue its task](tasks.md#continuing-the-work). [Agents that run on a runner](runs.md#agents-that-run-on-a-runner) has the details.

### Topics

When a chat with the bot has topics, each topic is a conversation of its own. It has its own history, its own runner session and its own [workspace](runs.md#managing-runs-over-http), and it doesn't wait for a turn in another topic. A chat without topics works as before, and so do messages outside any topic.

- `/new`, `/compact`, `/cancel` and `/resume` act on the topic they are sent in. Settings such as `/language`, `/timezone` and `/digest` belong to the account and apply everywhere.
- A reply, a notice or an approval card goes to the topic of the message it belongs to. A card's button continues the conversation the card came from, and a typed answer counts only in the same topic. An approval covers the call only in the topic that asked for it.
- A schedule wakes in the topic it was made in, and a callback URL reports back to the topic whose agent handed it out. The `schedules`, `runs` and `tasks` tools still list and manage the whole chat, and `/waiting` shows all of it.
- After `/new` in a topic, runners get a fresh workspace there. Outside topics, the workspace stays the same across `/new`.

Topics of a group forum work the same way.

Huginn doesn't create, rename or delete topics. If a topic is gone when Huginn sends to it, Telegram refuses the message. Huginn records the delivery as failed with `ThreadNotFound`, doesn't try again, and doesn't post it to the main chat instead, so nobody in the chat is told.

Huginn relies on Telegram to say which topic a message is in. If an app or Telegram leaves that out, the message is treated as sent outside any topic.

Topics share the chat's delivery queue: messages go out in order across all of them, so a send that Telegram slows down in one topic can delay another topic's reply.

### Sharing a chat with other bots and people

People and bots managed outside Huginn can stay in the chat. They may see
public messages, including any messages your app shares with Telegram.
Huginn ignores messages sent by bots, even when Telegram delivers them.
In shared groups it also ignores commands aimed at another bot and replies
to a named outside bot unless the sender addresses a participating bot.
An unrecognized mention ending in `bot` before any participating mention
keeps Huginn silent. Use `@all` first to ask all enrolled bots.

Messages sent on behalf of a chat, including anonymous administrator messages, have no personal identity. Ordinary groups accept them anonymously. Verified groups require the sender to use a personal account.

### Verified groups

Use this mode to choose bots inside Telegram without configuring a chat ID. Start with the two channels below. On each one, **replace** `shared_groups` with these settings. The IDs are numeric Telegram user IDs. Use your own values.

```yaml
    group_owner: 101
    group_users: [102, 103]
```

Register both webhooks. To receive plain text and mentions, make sure each bot can read group messages. See [Telegram's privacy mode rules](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get).

1. Invite both bots to the group. Each bot waits for its configured owner. A Telegram administrator has no special access to Huginn.
2. As user 101, send `/join@GardenBot` and then `/join@LibraryBot`. Wait for each response. Joining verifies the owner on that bot. The first bot owns the timeline permanently. Other bots join in command order.
3. As user 102 or 103, send `/verify@GardenBot` and `/verify@LibraryBot` in the group. Huginn checks the sender ID against each bot's list and remembers verification per group and bot across topics. A successful command requests a 👍 reaction and a refused command requests 👎. Telegram can suppress reactions.
4. Ask `@LibraryBot Which plants grow in shade?` or `@all Which plants grow in shade?`. For automatic discussion on ordinary text, set `discussion_rounds` on the first bot. The [discussion limits](discussions.md#configuring-limits) apply.

Huginn accepts input only if the sender is allowed and verified on every enrolled bot, even for a single mention. Adding another bot requires everyone to verify with it. Unverified people can still **read** public replies. Verification grants no personal memory or account access. Private messages and manually listed groups use their existing access rules.

After pending replies finish, the owner can send `/leave@LibraryBot` to clear that bot's enrollment and verifications. Remove the primary bot last and rejoin it first. Send each leave command before removing the bot from Telegram or deleting its channel or `group_owner` from `huginn.yaml`. If you removed the settings first, restore them and the webhook temporarily so the bot can process the command. Membership changes in Telegram alone do not update Huginn. A group below the minimum size stays silent. Removing an ID from a bot's settings blocks future group input after configuration reload. Work already accepted can finish.

### Share a group across bots

By default, two bots in the same group have separate histories. To share a public conversation, list the group's negative numeric chat ID under `shared_groups` on each participating channel. Give each bot its own token, webhook secret, `bot_username` without the @ sign and fixed `agent`. Each bot needs a different agent. The [configured limits](discussions.md#configuring-limits) allow two to eight bots by default. For example, these two bots share one group.

```yaml
channels:
  garden:
    kind: telegram
    token: ${GARDEN_TOKEN}
    secret_token: ${GARDEN_SECRET}
    bot_username: GardenBot
    shared_groups: [-1001234567890]
    agent: scout
  library:
    kind: telegram
    token: ${LIBRARY_TOKEN}
    secret_token: ${LIBRARY_SECRET}
    bot_username: LibraryBot
    shared_groups: [-1001234567890]
    agent: librarian
```

The first participating channel in the file owns the group's history and handles ordinary messages. Keep that order stable. Huginn does not merge earlier histories from the other channels. Each topic keeps its own timeline. A command such as `/help@LibraryBot` goes to that bot. Otherwise, the first participating username mentioned in the text or caption selects the bot. Names are case-insensitive. A command addressed to an unrelated bot is ignored.

Register every webhook and make sure the bots can receive group messages. Only the selected bot accepts its copy, even if all bots receive the message. If Telegram sends a message only to another bot, Huginn misses it. Huginn ignores messages from bots. A reply uses the responding agent's bot. Wait for pending deliveries to finish before changing the bot assignments.

Everyone in the group can see the replies. Huginn treats senders as anonymous in these shared turns, even if they linked an account in private. Personal memory, account bindings and personal commands stay out of the conversation. Use a private chat for account settings. Private chats and groups outside the list keep separate histories. A shared topic has one queue, so `/cancel` through any participating bot stops work for all of them in that topic.

To hear from everyone once, start a plain text message with `@all`, for example `@all Which plants grow in shade?` Each bot answers once in configuration order. There is no summary. This works in any shared group, even with automatic discussion off. The prefix takes precedence over later mentions. Use `@LibraryBot` instead to hear from that bot alone.

### Automatic discussion

Add `discussion_groups: [-1001234567890]` to the first bot in the example. Keep that group ID in each bot's `shared_groups`. Ordinary text now starts a [discussion](discussions.md#how-huginn-runs-a-group-discussion). Leave `discussion_groups` empty for the first bot to answer ordinary messages alone.

By default each round gives every bot one turn in configuration order. The first bot then summarizes the discussion after the last round. Set `discussion_rounds` on the first bot within the configured range (1 to 4 by default). Omit it to use `defaults.discussion.min_rounds`. This applies to all groups where that bot starts automatic discussions. With three bots and two rounds, the group gets six contributions and one summary. Huginn queues each reply as soon as the speaker finishes. Enable [autonomous discussions](discussions.md#let-speakers-choose-when-to-contribute) for passing, invitations and early agreement.

Mention a bot to get a single response or use `@all` for one round without a summary. Replies, attachments and commands never start discussions. Use `/cancel` to stop an active discussion.

### Approval cards

When a [permission rule](permissions.md#tool-permissions) says `ask`, the bot posts a card that shows the tool and its arguments, and the turn ends. The tool runs only after the person whose turn it was presses Approve. If the turn failed, was cancelled or was interrupted, its card no longer works, and pressing it asks the person to send the request again. An approval that is already being carried out is not undone.

Huginn saves a button press and queues its turn together. A typed answer stays with the turn that received it. If a worker stops, another can take over after the lease expires. The worker checks that the Telegram sender still belongs to the account that answered the card. Huginn withdraws any unused approval if the link changed, the turn failed or you stopped it.

## When something goes wrong

If a worker stops, another worker can [pick up the message](conversations.md#inbound-telegram-updates). Wait for a reply or a failure notice before sending it again. If the notice says that some actions may have finished, check what happened before retrying.

A failed turn posts a system notice in the chat, and a message that Telegram did not confirm is recorded as failed and never sent twice. [Conversations, delivery and failures](conversations.md#how-a-failure-reaches-you) lists each case.
