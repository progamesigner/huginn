# Architecture

This page describes how the code is organized and which rules the architecture tests enforce. Read it before you add a provider, a feature, or an extension.

## Dependency injection container

Runtime objects are wired through a homemade DI container in `lib/container`.

- `Container` itself only knows bind, resolve, contribute and collect, and lifecycle. It has no request scopes.
- The application object `App` in `app/core/application.py` extends it with `build(*providers)`, which registers providers in dependency order, and `running_in_mode(*modes)` for mode checks.
- Long-lived resources are bound as shared managers. The lifespan opens the container on startup and closes created instances in reverse order on shutdown.
- Endpoints receive container objects with `Depends(Provide(SomeType))` from `app.core.dependencies`.

`create()` in `bin/server.py` builds `App().build(SettingsProvider(), BootstrapProvider(), HuginnProvider(), HuginnEndpointProvider())` and returns the FastAPI app that `RouterProvider` assembles. `bin.server:create` is the sole ASGI factory entrypoint.

## Providers

- Each provider subclasses `ProviderContract` with a `__call__(container)` method and an optional `dependencies` tuple of provider classes.
- A provider takes no constructor arguments. Options come from `HuginnSettings`, so a provider wires the same whether it is listed or pulled in transitively.
- `SettingsProvider` binds settings only when none are bound yet. A test uses this to pin its own settings before calling `build()`.
- Providers live next to what they wire: core plumbing in `app/core/providers`, each feature slice in its own `providers.py`.
- Within a feature the providers are split. A `*Provider` binds services, and a sibling `*EndpointProvider` or `*CommandProvider` only mounts routes or commands on top of it.

`app/providers/` is the single composition root above both `app/features` and `app/exts`:

| File | Role |
| --- | --- |
| `features.py`, `endpoints.py` and `commands.py` | Hold the aggregates `HuginnProvider`, `HuginnEndpointProvider` and `HuginnCommandProvider`, which compose through `dependencies` alone. |
| `contributions.py` | The only place that fills a registry. |
| `telegram.py` | Hands the Telegram transport (its gateway factory and webhook route) to the feature that uses it. |

## Registries

Registries are built once and never change.

- A provider declares an item with `container.contribute(Item, factory)`.
- The registry's owner binds the registry from `container.collect(Item)`.
- The factories run at first resolution, so `SectionRegistry`, `ToolRegistry`, `ToolSourceRegistry`, `ChannelRegistry`, `CommandRegistry` and `BlobReferenceRegistry` see every contribution whatever order the providers ran in.
- An architecture test keeps `contribute` out of everything but `app/providers/`.

## Database access

Database writes take their transaction explicitly. `DatabaseContract` offers `session()` for reads, `transaction()` for writes (commit on a clean exit, roll back on an error) and `ping()`. A service opens one and hands it to the repositories it builds.

## Swapping implementations in tests

Tests swap implementations at the container level in one of three ways:

- Build an `App` from a different provider list.
- Copy the wiring into a fresh container with `container.to(Container)`.
- Wrap a call in `container.use(SomeType, fake)`.

## Feature boundaries

Which feature may import which is read off the wiring instead of being declared beside it.

- A feature may name another only when one of its providers depends, directly or transitively, on one of the other's providers.
- The feature graph this yields must stay acyclic.
- Both rules run in `tests/architecture/test_architecture.py`. Declaring the dependency in `providers.py` is what licenses the import, so the two cannot drift.

A feature exposes its public face and nothing else:

- The public face is `config` (the sections other sections validate their references into), `contracts`, `entities`, `exceptions`, and `providers`.
- Reaching into `services`, `repositories`, `sources`, `schemas`, or any other slice fails the check, and there is no exception list.
- A feature that needs more than another's public face needs a contract on the other side.

Naming and placement inside a feature:

- A feature's contracts front its services and are named `*ServiceContract` (`TurnServiceContract`, `TranscriptServiceContract`, `BlobServiceContract`), never a repository.
- Extension points a feature invites others to implement (`Tool`, `ToolSource`, `BlobReferenceSource`) carry no `Contract` suffix.
- `agents/contracts.py` declares `Tool` and `ToolSource`. `tools`, `mcp` and `skills` implement them and contribute their sources at the root, so `agents` never imports any of them.
- A feature's `entities.py` holds domain values built on `AppEntity` (anything with an identity) or `AppValue` from `app/core/schema.py`, strict and frozen like the `lib/llm` values.
- HTTP shapes live in the feature's `schemas.py` on `AppRequest` / `AppResponse`, and the ORM records sit behind `sources/`.

## What belongs in `app/core` and `lib/`

- `app/core` stays out of the feature rules. It holds only what the whole application needs: the config mechanism, the container plumbing, and providers for HTTP, Redis, Postgres, the LLM router, the clock, and logging.
- A capability that only some features use is a feature of its own, however infrastructural it looks. It owns its config section, its providers, and its contracts. `app/features/mcp` is exactly that: it is configured by `mcp_servers` and consumed by `agents` and `skills`.
- Packages under `lib/` never import one another, which an import-linter `independence` contract enforces.
- Where one `lib/` package needs another's capability, it declares the narrow shape it uses. `lib/llm`, `lib/decision` and `lib/mcp` each take an `HTTPConnector` that `HTTPClientManager` satisfies structurally.

## Extensions

- Extensions under `app/exts` hold vendor vocabulary and transport only: clients, payload types, exceptions, and for a transport its inbound endpoints and its gateways. They never hold providers or wiring. Which file names an ext uses is left to review.
- A feature reaches an ext only from its `repositories` or `sources`, and never names a vendor payload type.
- A transport is the other direction. It implements an `app/contracts` contract, and `app/providers/` wires it to the feature, so the feature is handed `ChannelGatewayFactoryContract` and never imports the ext.
- Inbound traffic from a vendor is a feature concern. The payload shape stays in the ext, while the signature check and the dispatch live in a feature slice that can reach the domain above it.

`app/exts/telegram` plus `app/features/channels/telegram` is the working example. A payment callback belongs in the same shape: one third-party webhook route under `/webhooks`, a registry mapping vendor kind to config model, and a per-vendor slice beneath it.

## Logging

Logs form a single structlog pipeline. By default it writes JSON lines on stderr, and stdout stays reserved for command output. It writes colored console lines when `configure_logging` gets `develop=True`.

How the pipeline is set up:

- `configure_logging` in `lib/observability` also bridges stdlib logging into the same processors, so third-party records come out in the same shape and carry the same request context.
- Its `capture` and `silence` parameters take logger names to route through the root pipeline or drop entirely.
- Nothing outside `lib/observability` looks a logger up, by `logging.getLogger` or `structlog.get_logger`. An architecture test holds that line.
- `LoggingProvider` owns the policy. It maps the container's `running_in_mode('dev')` to `develop`, captures the uvicorn loggers, silences uvicorn access logs, and binds `Logger` in the container.

How code gets a logger:

- Endpoints take one with `Depends(Provide(Logger))`.
- Services receive one at construction time and tag it with `.bind(component=...)`.
- Code under `lib/` is handed a logger the same way, typed as structlog's `BoundLogger` so no lib package depends on another. `configure_logging` formats the printf-style arguments those calls pass.
- `RequestContextMiddleware` binds a short `request_id` into structlog contextvars and onto the request for every request except the paths in `HUGINN_UNTRACED_PATHS` (the health probes by default). Every log line downstream carries it automatically.

What must stay out of the logs:

- Never log tokens, Authorization headers, or full message bodies.
- A webhook lands a receipt before it parses anything. That receipt carries metadata only: channel, byte count, and a truncated sha256 of the payload.
- The payload bytes reach the log on exactly one path: when the reader cannot parse them at all and nobody can fix that without seeing them.
- Vendor readers set `hide_input_in_errors`, so a logged validation failure says what was wrong without quoting what arrived. A payload gets into a log line only when a caller deliberately puts it there.
- `develop=True` is a data boundary, not a formatting switch. It drops the root level to DEBUG, where vendor SDKs log their full request bodies, including prompts and conversation history. `HUGINN_ENVIRONMENT` must therefore never be `dev` anywhere real traffic lands.

## Error handling

Errors follow four rules.

1. Expected failures and absences are return values.
   - A repository answers `T | None`.
   - A service answers `Result[T, E]` (`Ok` / `Err` from `lib/result`) whose `Err` holds an `*Error` instance.
   - `Option[T]` (`Some` / `Nothing`) is for chained operations, or for when "not found" and "found an empty value" need to stay distinct.
2. Only unrecoverable failures raise: programming errors, broken invariants, and infrastructure that cannot continue.
3. HTTP boundaries convert uniformly.
   - An endpoint calls `.unwrap()` on a `Result`, which raises an `Err`'s error.
   - Every error the API answers with subclasses `AppError` in `app/core/exceptions.py`, with a `status` and a `code` from the single `Code` table in `app/core/codespaces.py`. In that table the number is the code and the name is the error, so no two errors share one.
4. A single set of exception handlers is the only place that turns an exception into an RFC 9457 `application/problem+json` response with `type`, `title`, `status`, `detail`, `instance`, `code`, `error` and `request_id`.
   - The handlers are wired through `RouterManager`'s `exception_handlers` constructor argument.
   - Request validation failures add `details` naming where and what was wrong, never the input that arrived. Nothing else carries details.

Until `ty` narrows a generic class inside `match`, test `isinstance(result, Err)` or `isinstance(result, Ok)` first and read the other case on the fall-through, where the type arguments survive.
