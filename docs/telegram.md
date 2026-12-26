# Telegram

Telegram is the chat channel Huginn supports. Each entry under `channels` is one bot. Telegram calls Huginn's webhook for every message, so Huginn must be reachable from the internet over HTTPS.

The channel config has no sender allowlist: anyone who finds the bot can message it, and an unlinked sender is answered as an isolated anonymous user without personal memory. Keep that in mind when you choose what the bot's agents can do. [Identities](identities.md) covers linking people to accounts.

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

### Approval cards

When a [permission rule](permissions.md#tool-permissions) says `ask`, the bot posts a card that shows the tool and its arguments, and the turn ends. The tool runs only after the person whose turn it was presses Approve. If the turn failed, was cancelled or was interrupted, its card no longer works, and pressing it asks the person to send the request again. An approval that is already being carried out is not undone.

If the turn that follows the press fails, the bot asks the person to try again and gives the approval up, so the tool does not run later by itself. If Huginn had to start that turn by itself, because the first one was lost, it tries for 15 minutes. After that it closes the card and, if the person had approved, asks them to send the request again. This can take longer while another turn runs in the same topic, or when Huginn stopped during the turn: then it waits until the turn's timeout has passed.

## When something goes wrong

If a worker stops, another worker can [pick up the message](conversations.md#inbound-telegram-updates). Wait for a reply or a failure notice before sending it again. If the notice says that some actions may have finished, check what happened before retrying.

A failed turn posts a system notice in the chat, and a message that Telegram did not confirm is recorded as failed and never sent twice. [Conversations, delivery and failures](conversations.md#how-a-failure-reaches-you) lists each case.
