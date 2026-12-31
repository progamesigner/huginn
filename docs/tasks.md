# Tasks

A task keeps a goal that outlasts one reply, such as "tell me when the parcel arrives". It records what the person wants, how to tell that it is done and when to stop. The agent can check on it with a schedule, and the person can see at any time what waits for them.

## Setting it up

Give the agent a tool with `kind: tasks`. Add the `schedules` tool if it should check on tasks by itself, and `runs` if it should work on them in the background.

```yaml
version: 2
tools:
  tasks:
    kind: tasks
  schedules:
    kind: schedules
    executors: []

tasks:
  digest: "08:00"

agents:
  scout:
    tools: [tasks, schedules]
```

`tasks.digest` is optional, and each person can choose their own time. See [The digest](#the-digest).

## The life of a task

| Status | Meaning |
| --- | --- |
| `suggested` | The agent proposed it. The person has a card to accept or reject. |
| `active` | The agent may work on it. |
| `done`, `cancelled`, `expired` | Closed. A closed task cannot be opened again. |

- **Who can start one.** A task the person asked for is active at once. One the agent thought of itself is only suggested. Huginn checks this against its own records: in a turn that no person started, such as a scheduled check, a new task is always a suggestion. So is one made in a turn that an API key started without `X-Huginn-User`.
- **Before it is accepted.** Huginn refuses to link a schedule or a run to a suggested task. It can't recognize work that the agent starts without naming the task.
- **When it stops.** Every task has an end. It is 30 days after creation unless the agent sets another, and never more than 180 days after creation. An active task that runs out of time closes with a notice in the topic it was made in, which includes the last known state. A suggestion that nobody answered closes without a notice.
- **What counts as done.** With `completion: auto`, the agent closes the task when its condition holds. With `completion: review`, the person gets a card with the result and confirms it. If they reject the result, the task and its schedules go on. The agent picks one when it creates the task and can change it while the person is there.
- **Without a person.** A scheduled check or a background run can update the summary, complete the task or cancel it. Changing the goal, the end or the way it is confirmed takes a turn that a person started, and so does accepting or rejecting it in words.

A task belongs to its chat and stays open after `/new`. Its cards still work then, and an answer continues the conversation that the card came from. Every agent of the chat that has the tool can list and change the chat's tasks.

## Checking on a task

A check is a [schedule](automation.md#schedules) that carries the task's id in `task`. Each check starts with the task's current state and is told to stay silent when nothing changed that the person needs to know. Huginn doesn't enforce the silence: the agent decides what is worth a message.

Closing a task ends its schedules. Cancelling it also cancels its queued and running background runs. When a task is completed or runs out of time, a run that already started goes on to its end. When an agent cancels the task and Huginn stops in the middle, some runs can also be left going. A person who [stops the task](#stopping-a-task) ends all of it at once.

The chat stays free while a check runs, with or without an `executor`, and it hears about a check that failed. A check without an `executor` posts its answer, if it has one. [Native turns](automation.md#native-turns) says when such a check is tried again. A check with an `executor` posts no answer; the agent can use `notify_user`.

A run queued with the `runs` tool can carry a `task` too. Runs, schedules and questions that come out of a task's run belong to the same task.

## Stopping a task

A person can end a task without asking the agent:

- `/cancel` closes the tasks that the topic's unfinished runs work for.
- When nothing runs in the topic, `/cancel` lists the sender's active tasks there, each with a button that ends it.
- `/cancel <task id>` closes that task, whichever topic of the chat it belongs to.

Closing the task this way also ends its runs, schedules, open cards and callback URLs. [Stopping work](runs.md#stopping-work) says what can still happen after that. A linked account can close its own tasks and those that belong to nobody. The task of someone else stays open, and the reply says so when one of its runs was stopped.

## Continuing the work

The runs that an agent queues for a task with the `runs` tool go on from each other. They share one workspace, `task:<task id>`, and each resumes the session that the last successful run of the same agent left on the same executor. They take turns: the next one waits until the one before it ends.

- **By replying.** In Telegram, reply with text to the progress message of a run that has ended, and Huginn queues another run for the same task with your text as its instruction. It keeps the agent, the `kind` and the executors of the run you replied to, reports its end in the chat, and starts once a runner is free. While a run is still going, a reply steers it instead.
- **When a reply is an ordinary message.** This is the case when the run had no task, when the task is closed, when the reply carries a file, or when the person replying is not the linked account that both the task and the run belong to.
- **Starting over.** The agent can queue a run with `fresh`. It gets an empty workspace of its own and no session, and can work beside the task's other runs. Nothing continues from it: a reply to its progress message goes on in the workspace of the task.
- **What stays separate.** Scheduled checks, a run that one of these runs queues itself, and the runs of a person the task does not belong to each get a workspace of their own.
- **What is not guaranteed.** Another executor cannot resume the session, so it starts from the task's summary and the chat. The runner decides how long it keeps the files, and a different machine does not have them. A run that waits for an answer lets the next one of the task use the workspace. If the harness has lost the session, the run [starts again without it](runs.md#what-a-runner-does).

## What waits for the person

`/waiting` first lists what only the person can move on, across all topics of the chat:

- questions and approval cards that are still open;
- suggested tasks, and tasks whose result needs confirming;
- active tasks that end within 48 hours.

Below that it lists the other active tasks with their latest summary and end. Each list shows at most 20 lines and says how many more there are. The text of a card marked `sensitive` is replaced by `…`.

### The digest

Once a day, Huginn can send the first of these lists to each chat where something waits for the person. Each person decides when, for all their chats:

- `/digest 08:00` sets the time, `/digest off` stops the digest, and `/digest` shows the current setting. Changing it takes a private chat and a linked account.
- They can also ask an agent that has the `tasks` tool, for example "send me the digest at 9". The change is for the account of the person the agent is talking to.

`tasks.digest` is the time for everyone who has not chosen one. Without it, only people who chose a time get a digest. The time is in the person's [time zone](conversations.md#language-and-time-zones), or in `defaults.time_zone` when the account has none, and otherwise in UTC.

The digest goes to the chat outside any topic. Nothing is sent when nothing waits. In a group, it comes at the time of each person who has something waiting there, and each time it lists what waits for everyone.

A time set less than an hour after it has passed counts for the same day, so the digest comes at once unless the chat already got one since then.

If Huginn is down at that time, it sends the digest when it is back within an hour and otherwise skips the day. The digest works on channels that Huginn delivers to by itself, such as Telegram. HTTP clients read the list below instead.

## Tasks over HTTP

`GET /v1/tasks` lists tasks, newest first, as `{data, next_cursor}`. The key needs a `runs` block, as for schedules, and sees only its own agents. Tasks can't be created or edited over HTTP.

| Parameter | Meaning |
| --- | --- |
| `channel`, `chat` | The target, as for other endpoints. External targets require `chat`. |
| `agent` | Only the tasks of this agent. |
| `status` | One of the statuses above; repeat it for several. |
| `view` | `tasks` (the default), or `waiting` for what `/waiting` lists first. |
| `limit`, `cursor` | Paging, as in [other collections](http-api.md#conversations-and-event-streams). |

Each task has its `status` and a `state` that says what is going on: `suggested`, `working` (one of its runs is running), `needs_you` (a question is open), `review`, `waiting`, or how it ended. `next_check_at` is the next run of its schedules.

`PUT /v1/tasks/{id}/cancellation` ends a task as `/cancel <task id>` does and returns it. The key may end every task it can read, whoever it belongs to. Repeating the request is safe; a task that is already done or expired answers `409`.

`view=waiting` requires `chat`, is not paged and takes no `status`. Each item has a `reason` (`question`, `approval`, `suggestion`, `review` or `expiring`), a `text` that is empty for a sensitive card, and the `task_id` or `interaction_id` it is about.
