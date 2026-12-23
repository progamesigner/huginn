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
| `/new` | Starts a new conversation. Earlier messages leave the model's context. |
| `/compact` | Summarises the conversation to free up context. |
| `/cancel` | Stops the chat's queued and running runs. `/cancel <run id>` stops one. |
| `/register`, `/iam`, `/identity`, `/invite`, `/displayname` | Manage the sender's account. See [Registering from Telegram](identities.md#registering-from-telegram). |
| `/language`, `/timezone` | Show or change the account's language and time zone. See [Language and time zones](conversations.md#language-and-time-zones). |

While an agent works, Telegram shows the typing status. Replies arrive as completed segments. When a runner does the work, a silent progress message appears; replying to it steers the run and its Cancel button stops it. [Agents that run on a runner](runs.md#agents-that-run-on-a-runner) has the details.

### Approval cards

When a [permission rule](permissions.md#tool-permissions) says `ask`, the bot posts a card that shows the tool and its arguments, and the turn ends. The tool runs only after the person whose turn it was presses Approve. If the turn failed, was cancelled or was interrupted, its card no longer works, and pressing it asks the person to send the request again. An approval that is already being carried out is not undone.

If the turn that follows the press fails, the bot asks the person to try again and gives the approval up, so the tool does not run later by itself. If Huginn had to start that turn by itself, because the first one was lost, it tries for 15 minutes. After that it closes the card and, if the person had approved, asks them to send the request again. This can take longer while another turn runs in the chat, or when Huginn stopped during the turn: then it waits until the turn's timeout has passed.

## When something goes wrong

If Huginn stops or restarts while it works on a message, the person is asked to send it again. A message whose turn had not started is answered as usual. [Inbound Telegram updates](conversations.md#inbound-telegram-updates) has the exceptions.

A failed turn posts a system notice in the chat, and a message that Telegram did not confirm is recorded as failed and never sent twice. [Conversations, delivery and failures](conversations.md#how-a-failure-reaches-you) lists each case.
