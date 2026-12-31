# Huginn

[![CI](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml/badge.svg)](https://github.com/progamesigner/huginn/actions/workflows/checks.yaml)

Huginn is a self-hosted service that runs AI agents for people who want their own assistant behind Telegram or an HTTP API. It keeps each conversation in PostgreSQL, routes every message to the right agent, and gives agents tools, MCP servers, schedules and webhooks. An agent can answer through a model API, or hand the turn to a coding agent on another machine that pulls work from Huginn.

One YAML file declares the agents, models, tools and channels. Agent names, instructions and secrets live in that file and its environment, never in this repository.

## Get started

This path starts Huginn on your machine and gets one answer from an agent over HTTP. You need:

- [uv](https://docs.astral.sh/uv/), which installs Python 3.15 for you.
- Docker, for a throwaway PostgreSQL and Redis. Your own servers work too.
- An OpenAI API key. Each message you send makes a paid model call. To use Anthropic, Gemini or a gateway instead, see [Models and media tools](docs/models.md).

Get the code and its dependencies, then start the two databases. They listen on this machine only.

```sh
git clone https://github.com/progamesigner/huginn.git
cd huginn
uv sync
docker run -d --name huginn-postgres -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=huginn -e POSTGRES_PASSWORD=huginn -e POSTGRES_DB=huginn postgres:18
docker run -d --name huginn-redis -p 127.0.0.1:6379:6379 redis:8
```

Create `huginn.yaml` in the checkout. Git ignores this file, because a real one holds your agents' instructions.

```yaml
version: 2
providers:
  openai:
    adapter: openai
    api_key: ${OPENAI_API_KEY}

agents:
  helper:
    description: General assistant.
    instructions: You are a helpful assistant. Answer briefly.
    use: [openai/gpt-5-mini]

api_keys:
  local:
    token: ${HUGINN_KEY_LOCAL}
    agents: [helper]
    agent: helper
    runs: {executors: []}
```

Set these variables in every terminal you use below. `HUGINN_KEY_LOCAL` is the password for Huginn's HTTP API, so choose your own value.

```sh
export OPENAI_API_KEY=sk-...
export HUGINN_KEY_LOCAL=choose-a-long-random-string
export HUGINN_DATABASE_URL=postgresql+asyncpg://huginn:huginn@127.0.0.1:5432/huginn
export HUGINN_REDIS_URL=redis://127.0.0.1:6379/0
```

Check the config, create the tables and start the server. Leave it running.

```sh
uv run huginn config validate
uv run alembic upgrade default@head
uv run server
```

`config validate` prints a summary that ends with `api_keys: local (helper)`. In another terminal, check that the server is ready and send a message:

```sh
curl -fsS http://127.0.0.1:8000/readyz

curl -sS -X POST http://127.0.0.1:8000/v1/events \
  -H "Authorization: Bearer $HUGINN_KEY_LOCAL" \
  -H 'Content-Type: application/json' \
  -d '{"target":{"channel":"http","chat":"first"},"text":"Say hello","respond":true}'
```

`/readyz` answers `{"status":"ok","mcp":"ok"}`. The second response contains your message as an event, and a `run` for the reply. Copy `conversation_id` from it and read the conversation:

```sh
CONVERSATION=paste-the-conversation_id-here
curl -sS "http://127.0.0.1:8000/v1/conversations/$CONVERSATION/events" \
  -H "Authorization: Bearer $HUGINN_KEY_LOCAL"
```

After a few seconds the list has a second event with `"author": "agent"` and the answer in `content.text`. If it does not appear, read the run at the `run.url` from the first response: a failed model call shows there as `"status": "failed"` with an `error`.

When you are done, stop the server with Ctrl+C and remove the databases with `docker rm -f huginn-postgres huginn-redis`.

## Everyday use

- Talk to an agent from Telegram. Add a bot under `channels` and register its webhook: [Telegram](docs/telegram.md).
- Grow the config from `huginn.example.yaml`, which shows every section with invented names. Run `uv run huginn config validate` after each change, and restart the server to apply it. Huginn does not reload the file.
- Give agents memory and other tools by listing MCP servers under `mcp_servers`: [Configuration](docs/configuration.md#mcp-servers).
- Follow a reply as it is written with `GET /v1/runs/{id}/events`, and retry a write safely with an `Idempotency-Key` header: [HTTP API](docs/http-api.md).
- Before real traffic arrives, set `HUGINN_ENVIRONMENT=prod`. The default, `dev`, logs prompts and conversation history: [Deployment](docs/deployment.md).

## Documentation

| I want to… | Start here |
| --- | --- |
| Write or check `huginn.yaml`, keep secrets out of it, and share settings between agents | [Configuration](docs/configuration.md) |
| Choose providers and models, or add image, speech and transcription models | [Models and media tools](docs/models.md) |
| Connect a Telegram bot and see what people can send it | [Telegram](docs/telegram.md) |
| Ask one agent, hear from everyone or run several rounds | [Group discussions](docs/discussions.md) and [participant and round limits](docs/discussions.md#configuring-limits) |
| Follow one Telegram topic from a web app | [Verified groups](docs/telegram.md#verified-groups) and [HTTP access to Telegram](docs/http-api.md#share-a-verified-telegram-group-with-a-web-app) |
| Let speakers choose when to answer or use shared resources | [Autonomous discussions](docs/discussions.md#let-speakers-choose-when-to-contribute) and [group tools, MCP and runners](docs/group-capabilities.md) |
| Know what is stored, whether a message can be lost or sent twice, and how failures are reported | [Conversations, delivery and failures](docs/conversations.md) |
| Send messages, read conversations and follow replies from my own program | [HTTP API](docs/http-api.md) |
| Give an agent skills, personal commands, subagents, workflows or a shared brief | [Skills, commands, subagents, workflows and the brief](docs/assets.md) |
| Decide which tools run freely, ask a person first or are denied, run hooks, and let people configure their own agent | [Permissions, hooks and personal settings](docs/permissions.md) |
| Run agents on another machine, or queue and steer background work | [Runs and runners](docs/runs.md) |
| Let an agent follow a goal until it is done, and see what waits for a person | [Tasks](docs/tasks.md) |
| Start turns from a schedule, a GitHub or generic webhook, or a callback URL, and record decisions with a decision trigger | [Schedules, triggers and callbacks](docs/automation.md) |
| Invite people, link their Telegram and HTTP identities, and bind their memory | [Identities](docs/identities.md) |
| Run the container image, wire config and secrets, and publish a release | [Deployment](docs/deployment.md) |
| Move to a new version or convert an old config | [Upgrading](docs/upgrading.md) |
| Set up a checkout, run the tests and reproduce CI | [Development](docs/development.md) |
| Find where code belongs before adding a provider, feature or extension | [Architecture](docs/architecture.md) |
| Change the code with a coding agent | [AGENTS.md](AGENTS.md) |

### HTTP endpoints

Every endpoint the server answers, and the page that describes it. A test compares this table with the OpenAPI snapshot in `tests/contract/`.

| Endpoints | Page |
| --- | --- |
| `GET /healthz`, `GET /readyz` | [Health checks](docs/deployment.md#health-checks) |
| `GET /v1/models` | [Choosing a model and effort](docs/http-api.md#choosing-a-model-and-effort) |
| `POST /v1/events`, `GET /v1/events/{id}`, `POST /v1/events/{id}/revisions`, `PUT /v1/events/{id}/retraction`, `PUT` and `DELETE` `/v1/events/{id}/reaction` | [Writing events and starting replies](docs/http-api.md#writing-events-and-starting-replies), [group replies and discussions](docs/http-api.md#http-groups) |
| `GET` and `POST` `/v1/conversations`, `GET /v1/conversations/{id}`, `PUT /v1/conversations/{id}/closure`, `GET /v1/conversations/{id}/events` | [Conversations and event streams](docs/http-api.md#conversations-and-event-streams) |
| `PUT /v1/conversations/{id}/membership`, `GET` and `PUT` `/v1/conversations/{id}/agents` | [HTTP groups](docs/http-api.md#http-groups) |
| `POST /v1/interactions`, `GET /v1/interactions/{id}`, `PUT /v1/interactions/{id}/answer`, `PUT /v1/interactions/{id}/cancellation` | [Interactions](docs/http-api.md#interactions) |
| `POST /v1/blobs`, `GET /v1/blobs/{id}` | [Files](docs/http-api.md#files) |
| `GET` and `POST` `/v1/runs`, `GET /v1/runs/{id}`, `GET /v1/runs/{id}/events`, `PUT /v1/runs/{id}/cancellation`, `POST /v1/runs/{id}/steers` | [Managing runs over HTTP](docs/runs.md#managing-runs-over-http) |
| `POST /v1/attempts`, `PUT /v1/attempts/{id}/lease`, `POST /v1/attempts/{id}/events`, `PUT /v1/attempts/{id}/result`, `POST /v1/attempts/{id}/blobs`, `GET /v1/attempts/{id}/blobs/{blob}`, `/v1/worker/mcp` | [What a runner does](docs/runs.md#what-a-runner-does) |
| `GET` and `POST` `/v1/schedules`, `PATCH` and `DELETE` `/v1/schedules/{id}` | [Schedules over HTTP](docs/automation.md#schedules-over-http) |
| `GET /v1/tasks`, `PUT /v1/tasks/{id}/cancellation` | [Tasks over HTTP](docs/tasks.md#tasks-over-http) |
| `POST /v1/triggers/{name}`, `POST /v1/webhooks/{webhook_id}`, `POST /webhooks/github/{name}`, `POST /v1/callbacks/{token}` | [Webhook triggers](docs/automation.md#webhook-triggers) and [Callback URLs](docs/automation.md#callback-urls) |
| `GET` and `PATCH` `/v1/identity`, `POST /v1/identity/claim`, `POST /v1/identity/link`, `POST /v1/identity/invite` | [Registering over HTTP](docs/identities.md#registering-over-http) |
| `POST /webhooks/telegram` | [Register the webhook](docs/telegram.md#register-the-webhook) |

## Development

Huginn needs Python 3.15 and [uv](https://docs.astral.sh/uv/). From a checkout, install everything and run the checks before you send a change:

```sh
uv sync
uv run pre-commit run --all-files
uv run pytest -m 'not integration'
```

The first check runs the formatters, the type checker and the import rules. The unit tests need no database or network. `uv run pytest -m integration` starts throwaway PostgreSQL and Redis containers when Docker is available. [Development](docs/development.md) covers migrations and CI, and [Architecture](docs/architecture.md) the rules the architecture tests enforce.

## License

The source code and documentation for Huginn are licensed under the [Apache License 2.0](LICENSE). Third-party materials retain their own licenses.

Copyright (c) 2026 Yang Sheng Han
