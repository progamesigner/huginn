# Working on Huginn

Huginn runs AI agents for people over Telegram and HTTP. It stores each conversation, picks the agent that answers, and delivers the reply. Read README.md for what it does, then docs/conversations.md for what it promises about a message.

## What good work looks like here

- Behind every message is a person or a service waiting. Losing a message is the worst failure and sending one twice is the next, which is why a send with an unknown outcome is recorded as failed and never repeated. When you touch anything between accepting an event and delivering it, work out what a crash, a timeout or a second worker halfway through would leave in the database and in the chat.
- A failure has to reach whoever asked: a notice in the chat, a failed run, a failed receipt. One that only reaches the log has not been handled.
- Operators write `huginn.yaml` once and run it for months. Huginn keeps no old spellings, so a key you remove must fail loading with a message that names its replacement, and docs/upgrading.md must say how to convert.
- Several people share one process. An agent's memory scope, tools and files come from the verified identity of the turn, never from what a message or a model says. Check the indirect routes into another account's data: subagents, tools lent to runners, callbacks, schedules.
- Agent names, instructions, tokens and message text are private. Keep them out of logs, error responses and examples.

## How to know a change is right

- Run `uv run pre-commit run --all-files` and `uv run pytest -m 'not integration'`. CI also runs `uv run pytest -m integration`, which starts its own PostgreSQL and Redis containers.
- For a bug, first write a test that fails because of it. Delivery, locking and claiming are only proven against a real database, in tests/integration.
- A failing architecture test means the code is in the wrong place. Read docs/architecture.md before adding a provider, a feature or an extension.
- Test a migration on a database that already holds rows from the previous version.
- tests/contract holds the HTTP surface. A diff there means every client sees a change, and the endpoint table in README.md has to match.
- `huginn.example.yaml` must still pass `uv run huginn config validate`. Add each new option to it.

## Writing the documentation

- When a user or operator would see a difference, update the page in docs/ in the same change. The table in README.md lists the pages by task.
- Say what Huginn does not guarantee as plainly as what it does, and do not document a guarantee that no test holds.
- System notices and tool descriptions are documentation too. A notice needs all five locales. A model reads a tool description in the middle of a task, so tell it what to do next.
- Examples use invented names, never a real config, token or conversation.
